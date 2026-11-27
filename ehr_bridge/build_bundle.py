"""Builds the client package for ONA0067 - one folder (and zip) with everything needed to install and run the clinical
extract, assembled from the real sources so it can never drift from what was reviewed:

    dist/oregon_ehr_extract/
      README.md                    install + run steps (what each step does, PHI rules)
      requirements.txt             pinned Python packages (oracledb + its dependencies, cp315 wheels)
      setup.cmd                    installs requirements into the user profile (no admin) and checks the install
      1_test_queries.cmd           counts-only test of every query on sample patients (report safe to share)
      2_extract_by_person.cmd      version 1: CSVs for the patients in a PM PatientId list (pm_ids.txt)
      3_extract_all_patients.cmd   version 2: CSVs for every PM-linked patient (no person condition)
      4_run_audits.cmd             audit queries A0-A12 -> CSVs in reports (aggregates only, safe to share)
      5_test_file_access.cmd       checks that the document files on the shares can be read (counts only, safe to share)
      6_match_appointments.cmd     compares the future appointments of PM and the EHR (counts only, safe to share)
      app/                         segment_test.py, clinical_extract.py, run_audit.py
      queries/                     the full query pack (PM + EHR, both versions, audits, sign-off README)
      MANIFEST.txt                 build time + sha256 of every file (proves what was delivered)

Contains code and queries only - no data, no passwords, no connection secrets.
    python ehr_bridge/build_bundle.py            -> dist/oregon_ehr_extract/ + dist/oregon_ehr_extract_<date>.zip"""
from __future__ import annotations

import datetime
import hashlib
import shutil
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
QUERIES = ROOT / "sql" / "oregon_migration_queries"
NAME = "oregon_ehr_extract"
APP_FILES = ("segment_test.py", "clinical_extract.py", "run_audit.py", "file_access_test.py", "match_appointments.py")
SKIP = {"__pycache__", ".pytest_cache"}

SETUP_CMD = r"""@echo off
rem Installs the Python packages for the clinical extract into YOUR user profile (no admin rights needed).
cd /d "%~dp0"
py -m pip install --user --disable-pip-version-check -r requirements.txt || goto :failed
py -c "import oracledb; print('OK - oracledb', oracledb.__version__, 'installed')" || goto :failed
pause
exit /b 0
:failed
echo.
echo Setup FAILED - send the messages above (they contain no patient data).
pause
exit /b 1
"""

TEST_CMD = r"""@echo off
rem Runs every clinical query on 5 random sample patients and writes a COUNTS-ONLY report to the reports folder.
rem Read-only. The report has no names, IDs, dates or note text - safe to send back.
cd /d "%~dp0"
if not exist reports mkdir reports
py app\segment_test.py --out reports %*
pause
"""

BY_PERSON_CMD = r"""@echo off
rem VERSION 1 - BY PERSON: clinical CSVs for the PM PatientIds in a list file (one ID per line, from PM_E04).
rem Usage: 2_extract_by_person.cmd C:\oregon_extract\pm_ids.txt      (extra options, e.g. --segments S01,S03, are passed on)
rem Output is PHI and is written to %USERPROFILE%\oregon_extract on THIS machine only.
cd /d "%~dp0"
if "%~1"=="" (
  set /p IDS=Full path of the PM PatientId list file:
) else (
  set "IDS=%~1"
  shift
)
py app\clinical_extract.py --ids-file "%IDS%" %1 %2 %3 %4 %5 %6
pause
"""

ALL_CMD = r"""@echo off
rem VERSION 2 - ALL PATIENTS (no person condition): clinical CSVs for every PM-linked patient in the EHR.
rem Large - run outside clinic hours. Output is PHI and is written to %USERPROFILE%\oregon_extract on THIS machine only.
rem To continue a stopped run:  3_extract_all_patients.cmd --resume %USERPROFILE%\oregon_extract\run_YYYYMMDD_HHMMSS
cd /d "%~dp0"
py app\clinical_extract.py --all %*
pause
"""

AUDIT_CMD = r"""@echo off
rem Runs EHR audit queries and writes one CSV per query to the reports folder (counts / names only - safe to share).
rem Usage: 4_run_audits.cmd A6        4_run_audits.cmd A1 A4 A6        4_run_audits.cmd all   (all = heavy, after hours)
cd /d "%~dp0"
if "%~1"=="" (
  py app\run_audit.py A6
) else (
  py app\run_audit.py %*
)
pause
"""

FILE_ACCESS_CMD = r"""@echo off
rem Checks that this Windows account can READ the document files athenaFlow points at (sample, counts only - safe to share).
rem Read-only: reads the first 8 bytes of each sampled file, copies nothing. Run after hours.
cd /d "%~dp0"
py app\file_access_test.py %*
pause
"""

MATCH_CMD = r"""@echo off
rem Compares the future appointments of PM and the EHR (counts only - safe to share). Read-only. Windows login to PM.
cd /d "%~dp0"
set CFG=%~1
if "%CFG%"=="" set /p CFG=Full path of the sync agent agent_config.json: 
py app\match_appointments.py --config "%CFG%"
pause
"""

README = """# Oregon - clinical extract package (athenaFlow EHR on ONA0067)

Read-only. Runs the clinical queries signed off in `queries/README_clinical_signoff.md` and writes one CSV per query.
Built {built} from the project sources - see `MANIFEST.txt` for the checksum of every file.

## 1. Install (once)
1. Copy this folder to ONA0067, e.g. `C:\\oregon_ehr_extract`.
2. Double-click **`setup.cmd`**. It installs the pinned packages in `requirements.txt` into your user profile
   (no admin rights; downloads from pypi.org) and ends with `OK - oracledb 26.1.0 installed`.

## 2. Test the queries (counts only)
Double-click **`1_test_queries.cmd`** and type the `ONASMARTLINKS` password (not shown, not saved).
If you log in to the EHR database with your Windows account (SQL Developer: "OS Authentication"), open a Command
Prompt in this folder and add `--os-auth` to any script instead, e.g. `4_run_audits.cmd A8 --os-auth` or
`1_test_queries.cmd --os-auth` - no password is asked.
It runs every query on 5 random patients and writes `reports\\ona0067_segment_test_<date>.txt` - counts, rule
reasons and code values only, **no patient data**, safe to send back. Fix anything marked ERROR before step 3.

## 3. Extract
| Version | Run | Patients |
|---|---|---|
| 1 - by person | `2_extract_by_person.cmd C:\\oregon_extract\\pm_ids.txt` | exactly the PM PatientIds in the file (one per line; produce it with `queries\\1_pm_extract\\PM_E04_included_patient_ids.sql`), 500 per query |
| 2 - all patients | `3_extract_all_patients.cmd` | every PM-linked patient in the EHR, no person condition. The PM inclusion gate is not applied - filter on the PM-included list when loading |

## 4. Audits (counts only, for the sign-off)
`4_run_audits.cmd A6` (default) or `4_run_audits.cmd A1 A4` or `4_run_audits.cmd all` - one CSV per query in
`reports\\`. A6 shows where immunizations / surgical history / allergy history are kept; A7 is the document-user
worksheet the client fills in (which users are the practice's). A2, A3, A5, A6 and A7 read all documents /
observations - run them after hours.

Optional: `--segments S01,S03` runs only some queries; `--resume <run folder>` continues a stopped run without duplicates.

Output: `%USERPROFILE%\\oregon_extract\\run_<date_time>\\` - one CSV per query (`EHR_S01_problems.csv`, ...),
`extract_log.txt` (counts only) and `manifest.json` (progress, used by `--resume`).

## PHI rules
- The CSVs **are PHI**. They stay on ONA0067; the script refuses to write to `\\\\tsclient` or a network share.
  Move them only through the client-approved channel.
- Only the test report (step 2) and `extract_log.txt` may be shared - they contain counts only.
- The password is typed at the prompt each run and never stored.

## Contents
| Path | What |
|---|---|
| `app/segment_test.py` | counts-only query test (step 2) |
| `app/clinical_extract.py` | bulk extract to CSV (step 3), resumable |
| `app/run_audit.py` | audit queries to CSV (step 4) |
| `queries/3_ehr_extract/` | version 1 queries (by person, `:pm_patient_id`) - also runnable one patient at a time in SQL Developer |
| `queries/3_ehr_extract_all_patients/` | version 2 queries (no person condition) - generated from version 1 |
| `app/file_access_test.py` | can the document files on the shares be read? (counts only) |
| `queries/4_ehr_audit/` | audit queries A0-A12 (counts / location worksheet) |
| `queries/1_pm_extract/`, `queries/2_pm_audit/` | PM database queries (SSMS) incl. `PM_E04` patient list |
| `queries/README_clinical_signoff.md` | scope, rules, document mapping, audit gates, client decisions |
"""


def files_to_copy() -> list[tuple[Path, str]]:
    out = [(HERE / f, f"app/{f}") for f in APP_FILES] + [(HERE / "requirements.txt", "requirements.txt")]
    for p in sorted(QUERIES.rglob("*")):
        if p.is_file() and not SKIP & set(p.relative_to(QUERIES).parts):
            out.append((p, "queries/" + p.relative_to(QUERIES).as_posix()))
    return out


def build(dist: Path, today: str | None = None) -> tuple[Path, Path]:
    sys.path.insert(0, str(HERE))
    import build_all_patient_queries as gen
    if gen.main(["--check"]) != 0:
        raise SystemExit("version 2 queries are stale - run build_all_patient_queries.py first")
    built = today or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    target = dist / NAME
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for src, rel in files_to_copy():
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    generated = {"setup.cmd": SETUP_CMD, "1_test_queries.cmd": TEST_CMD, "2_extract_by_person.cmd": BY_PERSON_CMD,
                 "3_extract_all_patients.cmd": ALL_CMD,
                 "4_run_audits.cmd": AUDIT_CMD, "5_test_file_access.cmd": FILE_ACCESS_CMD,
                 "6_match_appointments.cmd": MATCH_CMD, "README.md": README.format(built=built)}
    for rel, text in generated.items():
        newline = "\r\n" if rel.endswith(".cmd") else "\n"     # cmd.exe needs CRLF
        (target / rel).write_text(text, encoding="utf-8", newline=newline)
    lines = [f"{NAME} built {built}", "sha256  path"]
    for p in sorted(x for x in target.rglob("*") if x.is_file()):
        lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(target).as_posix()}")
    (target / "MANIFEST.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    zpath = dist / f"{NAME}_{built[:10].replace('-', '')}.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(x for x in target.rglob("*") if x.is_file()):
            z.write(p, f"{NAME}/{p.relative_to(target).as_posix()}")
    return target, zpath


if __name__ == "__main__":
    folder, zp = build(ROOT / "dist")
    print(f"package: {folder}\nzip:     {zp}  ({zp.stat().st_size // 1024} KB)")
