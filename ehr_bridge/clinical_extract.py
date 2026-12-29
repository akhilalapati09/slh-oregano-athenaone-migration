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
from contextlib import contextmanager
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
ONA_PLACEHOLDER = "PVID IN (NULL)"                                   # the ona CTE of S09 / S11 without a user list
ONA_BOUND = "PVID IN (SELECT TO_NUMBER(COLUMN_VALUE) FROM TABLE(:ona_pvids))"   # ... with the client's user list bound
USER_PVIDS_COLUMN = "PVID"
SEGMENT_FILE = re.compile(r"EHR_(S\d\d)_.+\.sql")
EXCLUDED_SEGMENTS = ("S10",)           # per-document :sdid queries (document text, audit trail): not a by-person segment
CALL_TIMEOUT_MS = 3_600_000            # per database round trip; never unbounded
FETCH_ROWS = 5000                      # version 2 streams: never holds a whole segment in memory
TRANSIENT = ("ORA-03113", "ORA-03114", "ORA-03135", "ORA-12170", "ORA-12541", "ORA-12543", "ORA-12514", "ORA-01555",
             "DPY-4011", "DPY-6005", "DPY-1001",
             "ORA-00028", "ORA-02396", "ORA-02399", "ORA-03111")   # session killed / idle or connect time limit / break
MAX_ATTEMPTS = 4
TIMEOUT = ("DPY-4024", "ORA-03156", "ORA-01013")    # call timeout / user-requested cancel: never retried
BATCH = 500                            # version 1: PM PatientIds per query


class ExtractError(Exception):
    """A query failed for a non-transient reason (bad SQL, missing grant) - stops that query, not the run."""


class Transient(ExtractError):
    """Connection-level fault (dropped link, snapshot too old) - worth a bounded retry."""


class CommandTimeout(ExtractError):
    """A call ran past its call timeout, or the command's total time budget is used up. Not retried: the same query would
    time out again. The sync agent answers COMMAND_TIMEOUT."""


class QueriesFailed(ExtractError):
    """Raised after a run in which one or more queries failed (the others ran). keys = the failed query keys;
    timed_out = the run stopped at a CommandTimeout (the remaining queries were not started)."""
    def __init__(self, keys: list[str], timed_out: bool = False, codes: dict[str, str] | None = None):
        super().__init__(f"{len(keys)} queries failed: {', '.join(keys)}" + (" (time limit)" if timed_out else ""))
        self.keys = keys
        self.timed_out = timed_out
        self.codes = dict(codes or {})       # query key -> error_code(): database code only (ORA_00904), never text


_DB_CODE = re.compile(r"\b(ORA|DPY|DPI)-(\d{4,5})\b")


def error_code(exc: BaseException) -> str:
    """A shareable reason for a failure: the first database code in the exception or its causes ('ORA-00904' ->
    'ORA_00904'), else the class name of the innermost cause. The message text (it can quote values) is never returned."""
    seen, node, last = set(), exc, exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        if m := _DB_CODE.search(str(node)):
            return f"{m.group(1)}_{m.group(2)}"
        last, node = node, node.__cause__ or node.__context__
    return type(last).__name__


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
    """The by-person segment files (EHR_Snn_*.sql, never S10) of a version folder, only the given segments (e.g. ['S01',
    'S11']); all if none."""
    files = sorted(f for f in directory.glob("EHR_S*.sql")
                   if (m := SEGMENT_FILE.fullmatch(f.name)) and m.group(1) not in EXCLUDED_SEGMENTS)
    want = {s.strip().upper() for s in segments}
    return [f for f in files if f.name.split("_")[1] in want] if want else files


def read_user_pvids(path: Path) -> list[str]:
    """The client's user list for the ona CTE: a CSV with exactly one column PVID (user IDs only - never names), unique,
    in file order, blank lines skipped. Any other shape or a value that is not a whole number -> ExtractError (line number
    only, the value is never echoed)."""
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        if next(reader, None) != [USER_PVIDS_COLUMN]:
            raise ExtractError(f"{path.name}: needs exactly one column {USER_PVIDS_COLUMN}")
        seen: dict[str, None] = {}
        for n, row in enumerate(reader, start=2):
            if not "".join(row).strip():
                continue
            if len(row) != 1 or not re.fullmatch(r"-?\d{1,38}", row[0].strip()):
                raise ExtractError(f"{path.name}: line {n} is not a user ID")
            seen.setdefault(row[0].strip(), None)
    if not seen:
        raise ExtractError(f"{path.name}: no user IDs")
    return list(seen)


def bind_user_list(stmt: str) -> str:
    """The ona CTE placeholder -> the bound user list (:ona_pvids). Exactly one placeholder is expected."""
    if stmt.count(ONA_PLACEHOLDER) != 1:
        raise ExtractError(f"expected exactly one '{ONA_PLACEHOLDER}' in the statement, found {stmt.count(ONA_PLACEHOLDER)}")
    return stmt.replace(ONA_PLACEHOLDER, ONA_BOUND)


def _job(f: Path, stmts: list[str], i: int, **kw) -> dict:
    suffix = "" if len(stmts) == 1 else "_" + "ABCDEFGH"[i]
    return {"key": f"{f.stem}{suffix}", "file": f.name, "sha256": hashlib.sha256(f.read_bytes()).hexdigest()[:16],
            "placeholder_allowlist": ONA_PLACEHOLDER in stmts[i], "lists": {}, **kw}


def query_jobs(files: list[Path], user_pvids: list[str] | None = None) -> list[dict]:
    """Version 1: every statement of every by-person file -> per-patient job (batched) or lookup job (run once).
    user_pvids: the client's user list, bound into the ona CTE (job "lists" = its extra collection binds)."""
    jobs = []
    for f in files:
        stmts = st.statements(f.read_text(encoding="utf-8"))
        for i, s in enumerate(stmts):
            per_patient = "pm_patient_id" in st.binds(s)
            job = _job(f, stmts, i, per_patient=per_patient, stream=False, sql=batched(s) if per_patient else s)
            if user_pvids and job["placeholder_allowlist"]:
                job.update(sql=bind_user_list(job["sql"]), lists={"ona_pvids": list(user_pvids)}, placeholder_allowlist=False)
            jobs.append(job)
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
        self.call_timeout_ms, self.max_attempts, self.deadline = CALL_TIMEOUT_MS, MAX_ATTEMPTS, None

    @contextmanager
    def limits(self, call_timeout_ms: int, max_attempts: int, total_s: float):
        """Time limits for one command (the sync agent sets them per command kind): call timeout per database round trip,
        attempts for transient faults, and a total budget - no call may run past it. Restored afterwards."""
        saved = (self.call_timeout_ms, self.max_attempts, self.deadline)
        self.call_timeout_ms, self.max_attempts = call_timeout_ms, max_attempts
        self.deadline = time.monotonic() + total_s
        try:
            yield self
        finally:
            self.call_timeout_ms, self.max_attempts, self.deadline = saved
            if self.con is not None:
                self.con.call_timeout = self.call_timeout_ms

    def _left_s(self) -> float | None:
        return None if self.deadline is None else self.deadline - time.monotonic()

    def _arm(self) -> None:
        """Before every attempt: stop if the budget is used up, else cap the call timeout at the time left."""
        left = self._left_s()
        if left is not None and left <= 0:
            raise CommandTimeout("COMMAND_TIMEOUT: time budget used up")
        if self.con is None:
            self.open()
        ms = self.call_timeout_ms if left is None else min(self.call_timeout_ms, int(left * 1000))
        self.con.call_timeout = max(1, ms)

    def _backoff(self, attempt: int) -> None:
        pause = min(60, 2 ** attempt) + random.uniform(0, 1)
        left = self._left_s()
        time.sleep(pause if left is None else max(0.0, min(pause, left)))

    def open(self):
        self.con = self._connect(st.DB_USER, self.password, st.tns_dir())
        self.con.call_timeout = self.call_timeout_ms

    def _classify(self, e: Exception) -> ExtractError:
        msg = st.short_error(e, self.password)
        if any(code in msg for code in TIMEOUT):
            return CommandTimeout(msg)
        return Transient(msg) if any(code in msg for code in TRANSIENT) else ExtractError(msg)

    def _end_transaction(self):
        self.con.commit()                                   # ends the read-only transaction (nothing was written)
        self.con.cursor().execute("SET TRANSACTION READ ONLY")

    def fetch(self, sql: str, pm_ids: list[str] | None, binds: dict[str, str] | None = None,
              lists: dict[str, list[str]] | None = None) -> tuple[list[str], list[tuple]]:
        """Version 1: one batch query, all rows (a batch is small). Retries transient faults.
        binds: other named bind values, used when pm_ids is None (the sync agent's change query).
        lists: extra collection binds (SYS.ODCIVARCHAR2LIST), e.g. the ona user list."""
        for attempt in range(1, self.max_attempts + 1):
            self._arm()
            try:
                if self.ids_type is None:
                    self.ids_type = self.con.gettype("SYS.ODCIVARCHAR2LIST")
                bind = {"pm_ids": self.ids_type.newobject(pm_ids)} if pm_ids is not None else dict(binds or {})
                bind.update({name: self.ids_type.newobject(values) for name, values in (lists or {}).items()})
                cur = self.con.cursor(); cur.arraysize = 2000
                cur.execute(sql, bind)
                cols = [column_name(d[0]) for d in cur.description]
                rows = cur.fetchall()
                self._end_transaction()
                return cols, rows
            except Exception as e:  # noqa: BLE001 - classified, never swallowed
                err = self._classify(e)
                if not isinstance(err, Transient) or attempt == self.max_attempts:
                    self.close()            # never keep a connection that failed: the next call reconnects
                    raise err from e
                self.close()
                self._backoff(attempt)
        raise AssertionError("unreachable")

    def fetch_blob(self, sql: str, binds: dict[str, str], max_bytes: int) -> bytes | None:
        """One row, one BLOB column (the sync agent's embedded images): the bytes, read inside the read-only transaction
        (a LOB locator is not read after it ends); None when there is no row or the value is NULL. A value larger than
        max_bytes is not read (ValueError, a caller bug: the size is checked from the metadata first). Retries transient
        faults like fetch."""
        for attempt in range(1, self.max_attempts + 1):
            self._arm()
            try:
                cur = self.con.cursor()
                cur.execute(sql, dict(binds))
                row = cur.fetchone()
                value = None if row is None else row[0]
                if value is not None and hasattr(value, "size") and value.size() > max_bytes:
                    self._end_transaction()
                    raise ValueError("blob larger than max_bytes")
                data = None if value is None else bytes(value.read() if hasattr(value, "read") else value)
                self._end_transaction()
                return data
            except ValueError:
                raise
            except Exception as e:  # noqa: BLE001 - classified, never swallowed
                err = self._classify(e)
                if not isinstance(err, Transient) or attempt == self.max_attempts:
                    self.close()            # never keep a connection that failed: the next call reconnects
                    raise err from e
                self.close()
                self._backoff(attempt)
        raise AssertionError("unreachable")

    def fetch_blobs(self, sql: str, binds: dict[str, str], max_bytes: int) -> list[bytes]:
        """Every row's one BLOB column, in the query's order (a note's ML.DOCDATA2 segments, agent 3.8.3), read inside the
        read-only transaction; NULL values are left out. When the values together are larger than max_bytes none is read
        (ValueError). Retries transient faults like fetch."""
        for attempt in range(1, self.max_attempts + 1):
            self._arm()
            try:
                cur = self.con.cursor()
                cur.execute(sql, dict(binds))
                values = [row[0] for row in cur.fetchall() if row[0] is not None]
                if sum(v.size() if hasattr(v, "size") else len(v) for v in values) > max_bytes:
                    self._end_transaction()
                    raise ValueError("blobs larger than max_bytes")
                data = [bytes(v.read() if hasattr(v, "read") else v) for v in values]
                self._end_transaction()
                return data
            except ValueError:
                raise
            except Exception as e:  # noqa: BLE001 - classified, never swallowed
                err = self._classify(e)
                if not isinstance(err, Transient) or attempt == self.max_attempts:
                    self.close()            # never keep a connection that failed: the next call reconnects
                    raise err from e
                self.close()
                self._backoff(attempt)
        raise AssertionError("unreachable")

    def stream(self, sql: str, write_header, write_rows) -> int:
        """Version 2: one query, rows fetched FETCH_ROWS at a time and handed to the writer. Returns the row count.
        A fault is raised (transient ones as Transient) - the caller restarts the whole query."""
        self._arm()
        try:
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
        self.con, self.ids_type = None, None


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
            lists = {"lists": job["lists"]} if job.get("lists") else {}   # only S09 / S11 with a user list
            cols, rows = db.fetch(job["sql"], todo[n], **lists)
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
    failed, timed_out, codes = [], False, {}
    for j in jobs:
        try:
            run_job(db, j, batches, run_dir, prog, log)
        except ExtractError as e:          # one broken query must not stop the others - a time limit stops them all
            prog.job(j["key"])["status"] = "failed"; prog.save()
            failed.append(j["key"]); codes[j["key"]] = error_code(e); log(f"{j['key']}: FAILED - {e}")
            if isinstance(e, CommandTimeout):
                timed_out = True
                break
    log("Summary: " + ", ".join(f"{k} {v['rows']} rows {v['status']}" for k, v in prog.data["jobs"].items()))
    if failed:
        raise QueriesFailed(failed, timed_out, codes)


def _quiet(msg: str) -> None:
    """Default log of extract_for_ids: callers that need the progress lines pass their own."""


def extract_for_ids(db: Db, ids: list[str], out: Path, segments: list[str], batch: int = BATCH,
                    log=_quiet, user_pvids: list[str] | None = None) -> dict[str, int]:
    """Version 1 for exactly these (valid, de-duplicated) PM PatientIds into the existing folder `out`: one CSV per query
    (<query key>.csv) + manifest.json (resume state). segments e.g. ['S01', 'S09'], all (S00..S09, S11) if empty.
    user_pvids: the client's user list bound into the ona CTE of S09 / S11 (None = placeholder, nothing excluded).
    Returns rows written per query key; raises QueriesFailed (after running the others) if any query failed."""
    jobs = query_jobs(segment_files(SEGMENT_DIR, segments), user_pvids)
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
    ap.add_argument("--user-pvids", default="", help="version 1: the client's user list (CSV, one column PVID) for the "
                                                     "ona CTE of S09 / S11, e.g. etl/ref/oregano/ona_user_pvids.csv")
    a = ap.parse_args(argv)
    if not 1 <= a.batch <= 5000:
        ap.error("--batch must be 1..5000")
    if connect is None and not st.require_oracledb():
        return 2

    segments = a.segments.split(",") if a.segments else []
    files = segment_files(ALL_DIR if a.all else SEGMENT_DIR, segments)
    if not files:
        ap.error("no segment files selected")
    if a.user_pvids and a.all:
        ap.error("--user-pvids is for version 1 (by person) only")
    try:
        user_pvids = read_user_pvids(Path(a.user_pvids)) if a.user_pvids else None
    except OSError:
        ap.error("--user-pvids: file not readable")
    except ExtractError as e:
        ap.error(f"--user-pvids: {e}")
    jobs = all_jobs(files) if a.all else query_jobs(files, user_pvids)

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
            if user_pvids:
                log(f"user list: {len(user_pvids)} users bound into the ona CTE (owner OR signer rule)")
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
                extract_for_ids(db, ids, run_dir, segments, a.batch, log, user_pvids)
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
