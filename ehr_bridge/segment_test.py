"""Runs the clinical extraction segments (sql/oregon_migration_queries/3_ehr_extract) on ONA0067 for a few sample patients
and writes a COUNTS-ONLY report: does every query run, how many rows, what the include rules did, are athena's required
columns filled and dates well formed. READ-ONLY (read-only transaction, read-only login).

PHI: query results stay in memory and are discarded; the report holds counts, rule reasons and fixed code values only
(no names, IDs, dates or note text), so it is safe to send back. Patients are shown as P1..Pn.

Run on ONA0067 (once: py -m pip install --user oracledb):
    py \\\\tsclient\\C\\Users\\lovin\\Akhil\\Jobs\\Oregano\\ehr_bridge\\segment_test.py ^
       --out \\\\tsclient\\C\\Users\\lovin\\Akhil\\Jobs\\Oregano\\Exports
Options: --sample N (random PM-linked patients with signed documents, default 5) or --patients (prompts for PM PatientIds you
choose; they are not saved), --docs N (documents per patient for the text test, default 3)."""
from __future__ import annotations

import argparse
import collections
import datetime
import getpass
import glob
import os
import re
import socket
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
# queries next to the scripts in the client package (oregon_ehr_extract/app + /queries), else the repo layout
PACK = next((p for p in (_HERE.parent / "queries", _HERE.parent / "sql" / "oregon_migration_queries") if p.is_dir()),
            _HERE.parent / "sql" / "oregon_migration_queries")
TNS_ALIAS, DB_USER = "cpoemr.world", "ONASMARTLINKS"
CALL_TIMEOUT_MS = 180_000
MATCH = ("Client Record Number 1", "Last Name", "DOB")
REQUIRED = {  # athena 'Required' columns per segment (import specs) + the patient match key
    "EHR_S00_patient_scope.sql": (),
    "EHR_S01_problems.sql": ("Problem Code Type", "Problem Code"),
    "EHR_S02_medications.sql": ("Medication ID", "Concept Type"),
    "EHR_S03_allergies.sql": ("Allergy Code", "Allergy Concept Type"),
    "EHR_S04_immunizations.sql": ("Genus ID", "Concept Type", "Administered Date"),
    "EHR_S05_vitals.sql": ("Vital Name", "Value", "Date Recorded"),
    "EHR_S06_social_history.sql": ("Section Name", "Notes"),
    "EHR_S07_family_history.sql": ("Section Name", "Notes"),
    "EHR_S08_surgical_history.sql": ("Procedure Code Type", "Procedure"),
    "EHR_S09_documents_index.sql": ("Document Date/Time", "Document Category"),
}
YN = {"Y", "N"}
DOC_CATEGORIES = {
    "Encounter Document - Progress Note", "Encounter Document - Procedure Documentation", "Clinical Document - Consult Note",
    "Clinical Document - Operative Note", "Clinical Document - Admission/Discharge Summary",
    "Clinical Document - Emergency/Urgent Care", "Clinical Document", "Lab Result", "Imaging/Diagnostic Result",
    "Medical Record Document - Historical Medical Record", "Medical Record Document - Vaccination Record", "Phone Message",
    "Prescription - Prior Authorization Request", "Admin - Consent", "Admin - Signed Forms & Letters"}
CATEGORICAL = {  # code columns counted by value; ONLY these known values are printed, anything else counts as (other)
    "Problem Code Type": {"SNOMED", "ICD-10"}, "Concept Type": {"RxNorm_ID", "NDC", "CVX"},
    "Allergy Concept Type": {"NDC"}, "Procedure Code Type": {"SNOMED"},
    "Status": {"active", "resolved", "inactive", "0", "1"}, "Allergy Status": {"0", "1"},
    "Vital Name": {"Blood Pressure", "BMI", "Height", "Weight", "Pulse Rate", "Temperature", "Respiration Rate",
                   "O2 Saturation", "Head Circumference", "Waist Circumference", "Pain Scale"},
    "Section Name": {"SOCIALHISTORY", "FAMILYHISTORY"}, "Document Category": DOC_CATEGORIES,
    "src_category": DOC_CATEGORIES | {"DROP", "ASK", "UNMAPPED", "APPEND"},
    "practice_owned": {"OWNER", "SIGNER", "BOTH", "N", "UNCONFIRMED"}, "home_location_expected": YN, "src_origin": {"I", "E"},
    "src_ehr_status": {"A", "I", "X", "O"}, "restricted_chart": YN,
    "src_status": {"S", "U", "H", "A"}, "src_was_given": {"Y", "N"}, "src_med_category": {"N", "D"}}
DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}( \d{2}:\d{2})?$")
SAMPLE_SQL = """SELECT pm_id FROM (
  SELECT TRIM(e.EXTERNALID) AS pm_id
    FROM ML.DOCUMENT SAMPLE (0.05) d
    JOIN ML.EXTID e ON e.INTERNALID = d.PID AND e.EXTERNALSPACE = 1488220451000640
   WHERE d.STATUS = 'S'
   GROUP BY TRIM(e.EXTERNALID) ORDER BY DBMS_RANDOM.VALUE)
 WHERE ROWNUM <= :n"""


# ---------- SQL file handling (pure) ----------

def statements(sql: str) -> list[str]:
    """Split a script into statements on ';' outside string literals; drop comments (keep /*+ hints */)."""
    out, cur, i, n = [], [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            j = i + 1
            while j < n and not (sql[j] == "'" and (j + 1 >= n or sql[j + 1] != "'")):
                j += 2 if sql[j] == "'" else 1
            cur.append(sql[i:j + 1]); i = j + 1
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2); j = n if j < 0 else j + 2
            if sql.startswith("/*+", i):
                cur.append(sql[i:j])
            i = j
        elif sql.startswith("--", i):
            j = sql.find("\n", i); i = n if j < 0 else j
        elif c == ";":
            out.append("".join(cur)); cur = []; i += 1
        else:
            cur.append(c); i += 1
    out.append("".join(cur))
    cleaned = ["\n".join(ln.rstrip() for ln in s.strip().splitlines() if ln.strip()) for s in out]
    return [s for s in cleaned if s]


def binds(stmt: str) -> set[str]:
    """Bind variable names used by a statement (colons inside string literals ignored)."""
    return set(re.findall(r"(?<![\w:]):([A-Za-z_]\w*)", re.sub(r"'(?:[^']|'')*'", "''", stmt)))


def valid_pm_id(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9-]{1,20}", value or ""))


# ---------- metrics (pure; never keep free text or identifiers) ----------

def column_index(cols: list[str]) -> dict[str, int]:
    """Column name -> position, also reachable in lower case (Oracle upper-cases unquoted aliases like include_flag)."""
    idx = {c: i for i, c in enumerate(cols)}
    idx.update({c.lower(): i for i, c in enumerate(cols) if c.lower() not in idx})
    return idx


def literals(stmt: str) -> frozenset[str]:
    """String literals written in a query - the only exclude reasons the report may print."""
    return frozenset(s.replace("''", "'") for s in re.findall(r"'((?:[^']|'')*)'", stmt))


def metrics(file: str, cols: list[str], rows: list[tuple], known_reasons: frozenset[str] = frozenset()) -> dict:
    idx = column_index(cols)
    inc_i, rsn_i = idx.get("include_flag"), idx.get("exclude_reason")
    required = MATCH + REQUIRED.get(file, ()) if file in REQUIRED else ()
    m = {"rows": len(rows), "patients_with_rows": 1 if rows else 0, "include": collections.Counter(),
         "reasons": collections.Counter(), "required_blank": collections.Counter(), "bad_dates": collections.Counter(),
         "values": collections.defaultdict(collections.Counter),
         "missing_columns": sorted(c for c in required if c not in idx)}
    date_cols = [c for c in cols if c == "DOB" or c.endswith(("Date", "Date/Time")) or c == "VIS Given"]
    for r in rows:
        flag = r[inc_i] if inc_i is not None else "Y"
        m["include"][str(flag)] += 1
        if rsn_i is not None and r[rsn_i]:
            m["reasons"][str(r[rsn_i]) if str(r[rsn_i]) in known_reasons else "(other)"] += 1
        if flag == "Y":
            for c in required:
                if c in idx and (r[idx[c]] is None or str(r[idx[c]]).strip() == ""):
                    m["required_blank"][c] += 1
        for c in date_cols:
            v = r[idx[c]]
            if v not in (None, "") and not DATE_RE.match(str(v)):
                m["bad_dates"][c] += 1
        for c in sorted(CATEGORICAL & idx.keys()):
            v = "" if r[idx[c]] is None else str(r[idx[c]])
            m["values"][c]["(blank)" if v == "" else v if v in CATEGORICAL[c] else "(other)"] += 1
    return {k: (dict(v) if isinstance(v, collections.Counter) else {a: dict(b) for a, b in v.items()}
                if isinstance(v, collections.defaultdict) else v) for k, v in m.items()}


def merge(parts: list[dict]) -> dict:
    tot = {"rows": 0, "patients_with_rows": 0, "include": collections.Counter(), "reasons": collections.Counter(),
           "required_blank": collections.Counter(), "bad_dates": collections.Counter(),
           "values": collections.defaultdict(collections.Counter), "missing_columns": set()}
    for p in parts:
        tot["rows"] += p["rows"]; tot["patients_with_rows"] += p["patients_with_rows"]
        for k in ("include", "reasons", "required_blank", "bad_dates"):
            tot[k].update(p[k])
        for c, vals in p["values"].items():
            tot["values"][c].update(vals)
        tot["missing_columns"] |= set(p["missing_columns"])
    return {"rows": tot["rows"], "patients_with_rows": tot["patients_with_rows"],
            **{k: dict(tot[k]) for k in ("include", "reasons", "required_blank", "bad_dates")},
            "values": {c: dict(v) for c, v in tot["values"].items()}, "missing_columns": sorted(tot["missing_columns"])}


def render(res: dict) -> str:
    def kv(d: dict) -> str:
        return ", ".join(f"{k} {v}" for k, v in sorted(d.items(), key=lambda x: (-x[1], str(x[0])))) or "-"
    L = [f"ONA0067 clinical segment test  {res['started']}  host {res['host']}  patients tested: {res['patients']}",
         "Counts only - no patient values.", "", "== Table access (EHR_A0)"]
    L += [f"  [{s}] {t}" for t, s in res["access"]]
    for seg in res["segments"]:
        m = seg["metrics"]; secs = seg["seconds"] or [0]
        L += ["", f"== {seg['file']}  [{seg['status']}]  {m['rows']} rows, {m['patients_with_rows']}/{res['patients']} "
                  f"patients with rows, {max(secs):.1f}s max / {sum(secs) / len(secs):.1f}s avg per run"]
        if seg.get("error"):
            L.append(f"  error: {seg['error']}")
        if seg.get("lookup"):
            continue
        L.append(f"  include_flag: {kv(m['include'])}")
        if m["reasons"]:
            L.append(f"  exclude reasons: {kv(m['reasons'])}")
        L.append(f"  required columns blank (included rows): {kv(m['required_blank'])}")
        if m["bad_dates"]:
            L.append(f"  dates not MM/DD/YYYY: {kv(m['bad_dates'])}")
        if m["missing_columns"]:
            L.append(f"  MISSING athena columns: {', '.join(m['missing_columns'])}")
        for c, vals in sorted(m["values"].items()):
            L.append(f"  {c}: {kv(vals)}")
    d = res.get("documents")
    if d:
        L += ["", f"== EHR_S10_document_text_and_audit_trail.sql  [{d['status']}]  {d['docs']} documents tested"]
        if d.get("error"):
            L.append(f"  error: {d['error']}")
        L += [f"  with text {d['with_text']}, RTF {d['rtf']}, plain text {d['plain']}, no text {d['docs'] - d['with_text']}",
              f"  chunks {d['chunks']} (max per document {d['max_chunks']}), addenda parts {d['addenda']}, "
              f"oversize flagged {d['oversize']}",
              f"  audit trail rows {d['trail_rows']}; actions: {kv(d['actions'])}"]
    errors = sum(s["status"] == "ERROR" for s in res["segments"]) + (1 if d and d["status"] == "ERROR" else 0)
    L += ["", f"Summary: {len(res['segments']) + (1 if d else 0) - errors} OK, {errors} ERROR"]
    return "\n".join(L)


# ---------- database ----------

def require_oracledb() -> bool:
    """The one third-party package. Missing -> say exactly how to install it (no admin rights needed)."""
    try:
        import oracledb  # noqa: F401
        return True
    except ImportError:
        req = _HERE / "requirements.txt"
        if not req.exists():
            req = _HERE.parent / "requirements.txt"
        print(f"Python package 'oracledb' is not installed. Run setup.cmd in the package folder, or:\n"
              f'    py -m pip install --user -r "{req}"')
        return False


def tns_dir() -> str | None:
    cands = [os.environ.get("TNS_ADMIN", "")] + glob.glob(r"C:\CENTRI~1\Oracle\network\admin") + \
        glob.glob(r"C:\Centricity*\Oracle\network\admin") + glob.glob(r"C:\*\Oracle\network\admin")
    return next((c for c in cands if c and Path(c, "tnsnames.ora").exists()), None)


def thick_client() -> str | None:
    return next(iter(glob.glob(r"C:\CENTRI~1\Oracle\bin")), None)


def ask_password(os_auth: bool, prompt: str) -> str | None:
    """None = log in with the Windows account (--os-auth); otherwise the password typed at the prompt."""
    return None if os_auth else getpass.getpass(prompt)


def connect(user: str, password: str | None, config_dir: str | None):
    """password None = Oracle OS (external) authentication with the Windows account: thick mode only, no user name."""
    import oracledb
    if password is None:
        oracledb.init_oracle_client(lib_dir=thick_client())
        con = oracledb.connect(externalauth=True, dsn=TNS_ALIAS)
        con.call_timeout = CALL_TIMEOUT_MS
        con.cursor().execute("SET TRANSACTION READ ONLY")
        return con
    try:
        con = oracledb.connect(user=user, password=password, dsn=TNS_ALIAS, config_dir=config_dir)
    except oracledb.Error as e:  # old password verifier / unsupported in thin mode -> thick mode with the local client
        if not any(code in str(e) for code in ("DPY-3015", "DPY-3010", "DPY-4011")):
            raise
        oracledb.init_oracle_client(lib_dir=thick_client())
        con = oracledb.connect(user=user, password=password, dsn=TNS_ALIAS)
    con.call_timeout = CALL_TIMEOUT_MS
    con.cursor().execute("SET TRANSACTION READ ONLY")
    return con


def run(con, stmt: str, **params):
    cur = con.cursor(); cur.arraysize = 500
    cur.execute(stmt, {k: v for k, v in params.items() if k in binds(stmt)})
    cols = [d[0] for d in cur.description]
    return cols, cur.fetchall()


def short_error(e: Exception, password: str | None) -> str:
    line = str(e).splitlines()[0]
    return (line.replace(password, "***") if password else line)[:200]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sample", type=int, default=5, help="random PM-linked patients with signed documents (default 5)")
    ap.add_argument("--patients", action="store_true", help="prompt for PM PatientIds to test instead of sampling")
    ap.add_argument("--docs", type=int, default=3, help="documents per patient for the text test (default 3)")
    ap.add_argument("--user", default=DB_USER)
    ap.add_argument("--os-auth", action="store_true", help="log in with the Windows account (no password prompt)")
    ap.add_argument("--out", default=".", help="folder for the report")
    a = ap.parse_args(argv)
    if not require_oracledb():
        return 2
    seg_dir = PACK / "3_ehr_extract"
    files = sorted(p for p in seg_dir.glob("EHR_S*.sql") if not p.name.startswith("EHR_S10"))
    if not files:
        print(f"no segment files under {seg_dir}"); return 2
    pm_ids: list[str] = []
    if a.patients:
        pm_ids = [x.strip() for x in input("PM PatientIds to test, comma separated (not saved): ").split(",") if x.strip()]
        bad = [i for i, x in enumerate(pm_ids, 1) if not valid_pm_id(x)]
        if bad or not pm_ids:
            print(f"invalid PatientId at position(s) {bad or '-'}"); return 2
    password = ask_password(a.os_auth, f"Read-only password for {a.user}@{TNS_ALIAS} (not shown, not saved): ")
    res = {"started": f"{datetime.datetime.now():%Y-%m-%d %H:%M}", "host": socket.gethostname(), "access": [],
           "segments": [], "documents": None}
    try:
        con = connect(a.user, password, tns_dir())
    except Exception as e:  # noqa: BLE001 - report any connection failure plainly
        print("connect failed:", short_error(e, password)); return 1
    with con:
        for stmt in statements((PACK / "4_ehr_audit" / "EHR_A0_access_check.sql").read_text(encoding="utf-8")):
            name = re.search(r"'(\w+)' AS tbl", stmt).group(1)
            try:
                run(con, stmt); res["access"].append((name, "OK"))
            except Exception as e:  # noqa: BLE001
                res["access"].append((name, f"NO ACCESS - {short_error(e, password)}"))
        if not pm_ids:
            _, rows = run(con, SAMPLE_SQL, n=a.sample)
            pm_ids = [r[0] for r in rows]
        res["patients"] = len(pm_ids)
        sdids: list[int] = []
        for f in files:
            for k, stmt in enumerate(statements(f.read_text(encoding="utf-8"))):
                per_patient = "pm_patient_id" in binds(stmt)
                seg = {"file": f.name + ("" if k == 0 else f" (query {chr(65 + k)}, lookup)"), "status": "OK",
                       "seconds": [], "lookup": not per_patient, "error": None}
                parts = []
                for pid in (pm_ids if per_patient else [None]):
                    t0 = time.monotonic()
                    try:
                        cols, rows = run(con, stmt, pm_patient_id=pid)
                    except Exception as e:  # noqa: BLE001 - one failing query must not stop the test
                        seg["status"], seg["error"] = "ERROR", short_error(e, password); break
                    seg["seconds"].append(time.monotonic() - t0)
                    parts.append(metrics(f.name if per_patient else "", cols, rows, literals(stmt)))
                    if f.name.startswith("EHR_S09") and per_patient:
                        ci = column_index(cols); i, j = ci["src_document_id"], ci["include_flag"]
                        sdids += [r[i] for r in rows if r[j] == "Y"][:a.docs]
                    del rows
                seg["metrics"] = merge(parts)
                res["segments"].append(seg)
        res["documents"] = text_test(con, sdids, password)
    report = render(res)
    out = Path(a.out) / f"ona0067_segment_test_{datetime.datetime.now():%Y%m%d_%H%M%S}.txt"
    out.write_text(report + "\n", encoding="utf-8")
    print(report); print(f"\nreport written: {out}")
    failed = [s for s in res["segments"] if s["status"] == "ERROR"]
    return 1 if failed or (res["documents"] and res["documents"]["status"] == "ERROR") else 0


def text_test(con, sdids: list[int], password: str) -> dict:
    f = PACK / "3_ehr_extract" / "EHR_S10_document_text_and_audit_trail.sql"
    text_sql, trail_sql = statements(f.read_text(encoding="utf-8"))[:2]
    d = {"status": "OK", "error": None, "docs": len(sdids), "with_text": 0, "rtf": 0, "plain": 0, "chunks": 0,
         "max_chunks": 0, "addenda": 0, "oversize": 0, "trail_rows": 0, "actions": collections.Counter()}
    for sdid in sdids:
        try:
            cols, rows = run(con, text_sql, sdid=sdid)
            _, trail = run(con, trail_sql, sdid=sdid)
        except Exception as e:  # noqa: BLE001
            d["status"], d["error"] = "ERROR", short_error(e, password); break
        c = {n: i for i, n in enumerate(cols)}
        main_rows = [r for r in rows if r[c["IS_ADDENDUM"]] == 0]
        if main_rows:
            d["with_text"] += 1
            first = (main_rows[0][c["CHUNK_TEXT"]] or "").lstrip()
            d["rtf" if first.startswith("{\\rtf") else "plain"] += 1
        d["chunks"] += len(rows); d["max_chunks"] = max(d["max_chunks"], len(main_rows))
        d["addenda"] += len({r[c["PART_DOCUMENT_ID"]] for r in rows if r[c["IS_ADDENDUM"]] == 1})
        d["oversize"] += 1 if any(r[c["OVERSIZE_FLAG"]] == "Y" for r in rows) else 0
        d["trail_rows"] += len(trail); d["actions"].update(str(r[2]) for r in trail)
        del rows, trail
    d["actions"] = dict(d["actions"])
    return d


if __name__ == "__main__":
    sys.exit(main())
