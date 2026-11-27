"""Bulk clinical extract on ONA0067: runs the signed-off segment queries (EHR_S00..S09) and writes one CSV per query.
READ-ONLY (read-only login + read-only transactions). Two versions of the same queries:

  1. BY PERSON    sql/oregon_migration_queries/3_ehr_extract  (--ids-file / --patients)
                  The one patient filter in the link CTE is widened to a batch of patients (default 500 per query):
                  TRIM(e.EXTERNALID) = :pm_patient_id  ->  TRIM(e.EXTERNALID) IN (SELECT COLUMN_VALUE FROM TABLE(:pm_ids))
  2. ALL PATIENTS sql/oregon_migration_queries/3_ehr_extract_all_patients  (--all)
                  Same queries without the person condition (generated from 1 by build_all_patient_queries.py): every
                  PM-linked EHR chart, one streamed query per segment. The PM inclusion gate is NOT applied here
                  (obsolete PM patients may be in it) - filter on the PM-included list when loading.

PHI: the CSVs ARE PHI. They are written only to a LOCAL folder on this machine (UNC / \\\\tsclient paths are refused) and
must not leave it except through the client-approved channel. The log (extract_log.txt) holds counts only.

Patients in scope (pick one):
    --ids-file FILE   version 1: PM PatientIds, one per line (PM-included patients: PM_E04_included_patient_ids.sql)
    --patients        version 1: type a few PM PatientIds at a prompt (quick test; not saved)
    --all             version 2: no person condition - every PM-linked patient in the EHR

Run on ONA0067 (once: py -m pip install --user oracledb):
    py \\\\tsclient\\C\\Users\\lovin\\Akhil\\Jobs\\Oregano\\ehr_bridge\\clinical_extract.py ^
       --ids-file C:\\oregon_extract\\pm_ids.txt
    py \\\\tsclient\\C\\Users\\lovin\\Akhil\\Jobs\\Oregano\\ehr_bridge\\clinical_extract.py --all
Options: --out DIR (local, default %USERPROFILE%\\oregon_extract), --segments S01,S09 (default all), --batch N (default 500),
         --resume RUN_DIR (continue a stopped run; same patient list / version required).
Re-running with --resume is safe: finished batches (version 1) and finished queries (version 2) are skipped, and a
half-written batch or query is cut off before it is redone."""
from __future__ import annotations

import argparse
import csv
import datetime
import getpass
import hashlib
import json
import os
import random
import re
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import segment_test as st  # noqa: E402  (same folder: SQL splitting, ID validation, connection)

SEGMENT_DIR = st.PACK / "3_ehr_extract"
ALL_DIR = st.PACK / "3_ehr_extract_all_patients"
SINGLE = "TRIM(e.EXTERNALID) = :pm_patient_id"
BATCHED = "TRIM(e.EXTERNALID) IN (SELECT COLUMN_VALUE FROM TABLE(:pm_ids))"
NO_PERSON = "TRIM(e.EXTERNALID) IS NOT NULL"
CALL_TIMEOUT_MS = 3_600_000            # per database round trip; never unbounded
FETCH_ROWS = 5000                      # version 2 streams: never holds a whole segment in memory
TRANSIENT = ("ORA-03113", "ORA-03114", "ORA-03135", "ORA-12170", "ORA-12541", "ORA-12543", "ORA-12514", "ORA-01555",
             "DPY-4011", "DPY-6005", "DPY-1001")
MAX_ATTEMPTS = 4
BATCH = 500                            # version 1: PM PatientIds per query


class ExtractError(Exception):
    """A query failed for a non-transient reason (bad SQL, missing grant) - stops that query, not the run."""


class Transient(ExtractError):
    """Connection-level fault (dropped link, snapshot too old) - worth a bounded retry."""


class QueriesFailed(ExtractError):
    """Raised after a run in which one or more queries failed (the others ran). keys = the failed query keys."""
    def __init__(self, keys: list[str]):
        super().__init__(f"{len(keys)} queries failed: {', '.join(keys)}")
        self.keys = keys


# ---------- pure helpers ----------

def _rewrite(stmt: str, new: str) -> str:
    if stmt.count(SINGLE) != 1:
        raise ExtractError(f"expected exactly one '{SINGLE}' in the statement, found {stmt.count(SINGLE)}")
    out = stmt.replace(SINGLE, new)
    if ":pm_patient_id" in out:
        raise ExtractError(":pm_patient_id still used outside the link CTE")
    return out


def batched(stmt: str) -> str:
    """Version 1: patient filter -> batch of patients. Exactly one patient filter is expected (the shared link CTE)."""
    return _rewrite(stmt, BATCHED)


def all_patients(stmt: str) -> str:
    """Version 2: patient filter removed (no person condition)."""
    return _rewrite(stmt, NO_PERSON)


def read_ids(lines) -> tuple[list[str], int]:
    """PM PatientIds from text lines: trimmed, de-duplicated (order kept). Blank, '#' comment and header lines are skipped.
    Returns (ids, invalid_count); invalid values are counted, never echoed."""
    seen, ids, bad = set(), [], 0
    for raw in lines:
        v = raw.strip().strip('"').strip()
        if not v or v.startswith("#") or re.search(r"patient|record number", v, re.I):
            continue
        if not st.valid_pm_id(v):
            bad += 1
        elif v not in seen:
            seen.add(v); ids.append(v)
    return ids, bad


def network_path(path: str) -> bool:
    """A UNC share or \\\\tsclient redirect - not a local drive on this machine."""
    p = str(path)
    return p.startswith(("\\\\", "//")) or "tsclient" in p.lower()


def local_out_dir(path: str) -> Path:
    """The CSVs are PHI: only a local drive on this machine is allowed (no UNC share, no \\\\tsclient redirect)."""
    p = str(path)
    if network_path(p):
        raise SystemExit("Output is PHI: --out must be a LOCAL folder on this machine (not \\\\tsclient or a network share).")
    return Path(p)


def column_name(name: str) -> str:
    """Oracle upper-cases unquoted aliases (src_ehr_mrn -> SRC_EHR_MRN): give those back their written lower case.
    Quoted athena headers ('Last Name', 'DOB') are kept exactly."""
    return name.lower() if name == name.upper() and "_" in name else name


def cell(v) -> str:
    if v is None:
        return ""
    if hasattr(v, "read"):          # LOB fallback
        v = v.read()
    return str(v)


def chunks(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def ids_digest(ids: list[str]) -> str:
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()


def segment_files(directory: Path, segments: list[str]) -> list[Path]:
    """The segment files (EHR_S00..S09) of a version folder, only the given segments (e.g. ['S01', 'S09']); all if none."""
    files = sorted(directory.glob("EHR_S0*.sql"))
    want = {s.strip().upper() for s in segments}
    return [f for f in files if f.name.split("_")[1] in want] if want else files


def _job(f: Path, stmts: list[str], i: int, **kw) -> dict:
    suffix = "" if len(stmts) == 1 else "_" + "ABCDEFGH"[i]
    return {"key": f"{f.stem}{suffix}", "file": f.name, "sha256": hashlib.sha256(f.read_bytes()).hexdigest()[:16],
            "placeholder_allowlist": "PVID IN (NULL)" in stmts[i], **kw}


def query_jobs(files: list[Path]) -> list[dict]:
    """Version 1: every statement of every by-person file -> per-patient job (batched) or lookup job (run once)."""
    jobs = []
    for f in files:
        stmts = st.statements(f.read_text(encoding="utf-8"))
        for i, s in enumerate(stmts):
            per_patient = "pm_patient_id" in st.binds(s)
            jobs.append(_job(f, stmts, i, per_patient=per_patient, stream=False, sql=batched(s) if per_patient else s))
    return jobs


def all_jobs(files: list[Path]) -> list[dict]:
    """Version 2: the generated all-patient files, run as they are. Any bind left means the files are stale."""
    jobs = []
    for f in files:
        stmts = st.statements(f.read_text(encoding="utf-8"))
        for i, s in enumerate(stmts):
            if st.binds(s):
                raise ExtractError(f"{f.name}: bind variables in an all-patient query - re-run build_all_patient_queries.py")
            jobs.append(_job(f, stmts, i, per_patient=False, stream=True, sql=s))
    return jobs


# ---------- progress (resume) ----------

class Progress:
    """manifest.json: per job, batches done + CSV byte size at that point. Written after every finished batch / query."""
    def __init__(self, run_dir: Path, digest: str, batch: int):
        self.path = run_dir / "manifest.json"
        self.data = {"ids_sha256": digest, "batch": batch, "jobs": {}}
        if self.path.exists():
            old = json.loads(self.path.read_text(encoding="utf-8"))
            if old.get("ids_sha256") != digest or old.get("batch") != batch:
                raise SystemExit("--resume: the patient list, version or --batch differs from the original run. "
                                 "Use the same ones.")
            self.data = old

    def job(self, key: str) -> dict:
        return self.data["jobs"].setdefault(key, {"done": 0, "bytes": 0, "rows": 0, "status": "pending"})

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)


# ---------- database ----------

class Db:
    """Connection with read-only transactions, one per query (a short snapshot per batch avoids ORA-01555 on a long run).
    Transient faults reconnect with bounded backoff; anything else is raised as ExtractError."""
    def __init__(self, password: str | None, connect=None):   # None = Windows (OS) authentication
        self.password, self._connect, self.con, self.ids_type = password, connect or st.connect, None, None

    def open(self):
        self.con = self._connect(st.DB_USER, self.password, st.tns_dir())
        self.con.call_timeout = CALL_TIMEOUT_MS

    def _classify(self, e: Exception) -> ExtractError:
        msg = st.short_error(e, self.password)
        return Transient(msg) if any(code in msg for code in TRANSIENT) else ExtractError(msg)

    def _end_transaction(self):
        self.con.commit()                                   # ends the read-only transaction (nothing was written)
        self.con.cursor().execute("SET TRANSACTION READ ONLY")

    def fetch(self, sql: str, pm_ids: list[str] | None,
              binds: dict[str, str] | None = None) -> tuple[list[str], list[tuple]]:
        """Version 1: one batch query, all rows (a batch is small). Retries transient faults.
        binds: other named bind values, used when pm_ids is None (the sync agent's change query)."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                if self.con is None:
                    self.open()
                    self.ids_type = self.con.gettype("SYS.ODCIVARCHAR2LIST")
                bind = {"pm_ids": self.ids_type.newobject(pm_ids)} if pm_ids is not None else dict(binds or {})
                cur = self.con.cursor(); cur.arraysize = 2000
                cur.execute(sql, bind)
                cols = [column_name(d[0]) for d in cur.description]
                rows = cur.fetchall()
                self._end_transaction()
                return cols, rows
            except Exception as e:  # noqa: BLE001 - classified, never swallowed
                err = self._classify(e)
                if not isinstance(err, Transient) or attempt == MAX_ATTEMPTS:
                    raise err from e
                self.close()
                time.sleep(min(60, 2 ** attempt) + random.uniform(0, 1))
        raise AssertionError("unreachable")

    def stream(self, sql: str, write_header, write_rows) -> int:
        """Version 2: one query, rows fetched FETCH_ROWS at a time and handed to the writer. Returns the row count.
        A fault is raised (transient ones as Transient) - the caller restarts the whole query."""
        try:
            if self.con is None:
                self.open()
            cur = self.con.cursor(); cur.arraysize = FETCH_ROWS
            cur.execute(sql)
            write_header([column_name(d[0]) for d in cur.description])
            total = 0
            while True:
                rows = cur.fetchmany(FETCH_ROWS)
                if not rows:
                    break
                write_rows(rows); total += len(rows)
            self._end_transaction()
            return total
        except Exception as e:  # noqa: BLE001 - classified, never swallowed
            err = self._classify(e)
            self.close()
            raise err from e

    def close(self):
        try:
            if self.con is not None:
                self.con.close()
        except Exception:  # noqa: BLE001 - closing a broken connection
            pass
        self.con = None


# ---------- run ----------

def batch_job(db: Db, job: dict, batches: list[list[str]], out: Path, state: dict, prog: Progress, log) -> None:
    """Version 1: one query per batch, appended; manifest saved after each batch so a re-run continues there."""
    if out.exists():                                   # cut off a half-written batch from a stopped run
        with open(out, "r+b") as fh:
            fh.truncate(state["bytes"])
    todo = batches if job["per_patient"] else [None]
    with open(out, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        for n in range(state["done"], len(todo)):
            cols, rows = db.fetch(job["sql"], todo[n])
            if fh.tell() == 0:
                w.writerow(cols)
            w.writerows([cell(v) for v in r] for r in rows)
            fh.flush()
            state.update(done=n + 1, bytes=fh.tell(), rows=state["rows"] + len(rows), status="running")
            prog.save()
            if job["per_patient"]:
                log(f"{job['key']}: batch {n + 1}/{len(todo)} +{len(rows)} rows (total {state['rows']})")


def stream_job(db: Db, job: dict, out: Path, state: dict, prog: Progress, log) -> None:
    """Version 2: whole query into the CSV; restarted from an empty file on a transient fault (bounded, with backoff)."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        with open(out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            seen = {"n": 0, "next_log": 100_000}

            def rows_out(rows):
                w.writerows([cell(v) for v in r] for r in rows)
                seen["n"] += len(rows)
                if seen["n"] >= seen["next_log"]:
                    fh.flush(); log(f"{job['key']}: {seen['n']} rows so far"); seen["next_log"] += 100_000
            try:
                total = db.stream(job["sql"], w.writerow, rows_out)
            except Transient as e:
                if attempt == MAX_ATTEMPTS:
                    raise
                log(f"{job['key']}: connection fault ({e}) - restarting this query, attempt {attempt + 1}")
                time.sleep(min(60, 2 ** attempt) + random.uniform(0, 1))
                continue
        state.update(done=1, bytes=out.stat().st_size, rows=total)
        return


def run_job(db: Db, job: dict, batches: list[list[str]], run_dir: Path, prog: Progress, log) -> None:
    state = prog.job(job["key"])
    if state["status"] == "done":
        log(f"{job['key']}: already done ({state['rows']} rows) - skipped"); return
    out, started = run_dir / f"{job['key']}.csv", time.time()
    if job["stream"]:
        stream_job(db, job, out, state, prog, log)
    else:
        batch_job(db, job, batches, out, state, prog, log)
    state["status"] = "done"; prog.save()
    log(f"{job['key']}: DONE {state['rows']} rows in {time.time() - started:.0f}s")


def run_jobs(db: Db, jobs: list[dict], batches: list[list[str]], run_dir: Path, prog: Progress, log) -> None:
    """Every job in turn; one broken query does not stop the others. Raises QueriesFailed at the end if any failed."""
    failed = []
    for j in jobs:
        try:
            run_job(db, j, batches, run_dir, prog, log)
        except ExtractError as e:          # one broken query must not stop the others
            prog.job(j["key"])["status"] = "failed"; prog.save()
            failed.append(j["key"]); log(f"{j['key']}: FAILED - {e}")
    log("Summary: " + ", ".join(f"{k} {v['rows']} rows {v['status']}" for k, v in prog.data["jobs"].items()))
    if failed:
        raise QueriesFailed(failed)


def _quiet(msg: str) -> None:
    """Default log of extract_for_ids: callers that need the progress lines pass their own."""


def extract_for_ids(db: Db, ids: list[str], out: Path, segments: list[str], batch: int = BATCH,
                    log=_quiet) -> dict[str, int]:
    """Version 1 for exactly these (valid, de-duplicated) PM PatientIds into the existing folder `out`: one CSV per query
    (<query key>.csv) + manifest.json (resume state). segments e.g. ['S01', 'S09'], all (S00..S09) if empty.
    Returns rows written per query key; raises QueriesFailed (after running the others) if any query failed."""
    jobs = query_jobs(segment_files(SEGMENT_DIR, segments))
    prog = Progress(out, ids_digest(ids), batch)
    run_jobs(db, jobs, chunks(ids, batch), out, prog, log)
    return {j["key"]: prog.job(j["key"])["rows"] for j in jobs}


def main(argv: list[str] | None = None, connect=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--ids-file"); src.add_argument("--patients", action="store_true")
    src.add_argument("--all", action="store_true")
    ap.add_argument("--out", default=os.path.join(os.path.expanduser("~"), "oregon_extract"))
    ap.add_argument("--segments", default="", help="e.g. S01,S09 (default: S00-S09)")
    ap.add_argument("--batch", type=int, default=BATCH)
    ap.add_argument("--resume", default="")
    ap.add_argument("--os-auth", action="store_true", help="log in with the Windows account (no password prompt)")
    a = ap.parse_args(argv)
    if not 1 <= a.batch <= 5000:
        ap.error("--batch must be 1..5000")
    if connect is None and not st.require_oracledb():
        return 2

    segments = a.segments.split(",") if a.segments else []
    files = segment_files(ALL_DIR if a.all else SEGMENT_DIR, segments)
    if not files:
        ap.error("no segment files selected")
    jobs = all_jobs(files) if a.all else query_jobs(files)

    run_dir = local_out_dir(a.resume) if a.resume else \
        local_out_dir(a.out) / f"run_{datetime.datetime.now():%Y%m%d_%H%M%S}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log_fh = open(run_dir / "extract_log.txt", "a", encoding="utf-8")

    def log(msg: str):
        line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
        print(line); log_fh.write(line + "\n"); log_fh.flush()

    db = None
    try:
        if a.all:
            batches = []
            prog = Progress(run_dir, "ALL-PATIENTS", 0)
            log(f"run {run_dir.name} on {socket.gethostname()}: version 2 ALL PATIENTS (no person condition), "
                f"{len(jobs)} queries. PM inclusion gate not applied - filter on the PM-included list when loading.")
        else:
            if a.ids_file:
                ids, bad = read_ids(Path(a.ids_file).read_text(encoding="utf-8-sig").splitlines())
            else:
                ids, bad = read_ids(input("PM PatientIds, comma separated (not saved): ").split(","))
            if not ids:
                log("no valid PM PatientIds - nothing to do"); return 2
            Progress(run_dir, ids_digest(ids), a.batch)     # a --resume with another list stops here, before the password
            batches = chunks(ids, a.batch)
            log(f"run {run_dir.name} on {socket.gethostname()}: version 1 BY PERSON, {len(ids)} patients "
                f"({bad} invalid lines skipped), {len(batches)} batches of <= {a.batch}, {len(jobs)} queries")
        for j in jobs:
            kind = "all patients" if j["stream"] else "per patient" if j["per_patient"] else "lookup"
            log(f"query {j['key']} ({j['file']} sha256 {j['sha256']}) {kind}")
            if j["placeholder_allowlist"]:
                log(f"  NOTE {j['key']}: user allowlist not signed off yet (ona CTE = NULL) - no document excluded by ownership")
        db = Db(st.ask_password(a.os_auth, f"Password for {st.DB_USER} (not shown, not saved): "), connect)
        failed = []
        try:
            if a.all:
                run_jobs(db, jobs, batches, run_dir, prog, log)
            else:
                extract_for_ids(db, ids, run_dir, segments, a.batch, log)
        except QueriesFailed as e:
            failed = e.keys
            log(f"{len(failed)} queries failed: {', '.join(failed)}. Fix and re-run with --resume {run_dir}")
        log(f"CSV folder (PHI - keep on this machine): {run_dir}")
        return 1 if failed else 0
    finally:
        if db is not None:
            db.close()
        log_fh.close()


if __name__ == "__main__":
    sys.exit(main())
