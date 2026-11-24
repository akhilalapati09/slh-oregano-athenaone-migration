"""Runs the client migration ETL on the client's AWS box, step by step (see etl/ARCHITECTURE.md).

   python etl/run_etl.py oregano                  # full run
   python etl/run_etl.py oregano --from-step 30   # re-run processing onward (e.g. after a crosswalk change)
   python etl/run_etl.py oregano --no-export      # build and check everything, write no files
   python etl/run_etl.py oregano --src-db oregano_stage        # read the sync staging database instead of the restore
   python etl/run_etl.py oregano --upload-ehr-mrn <file.csv>   # validate + upload the EHR MRN crosswalk (then run from 22)

Each step's SQL is sent to the box through SSM and executed by sqlcmd against the working database; the source
database (the restored copy, or with --src-db the sync staging database) is only read. Progress, row counts, rule
statistics, data-quality and reconciliation are stored in etl.* and printed here - counts and rule names only, never
patient data.
"""
from __future__ import annotations

import argparse
import csv
import re
import shlex
import sys
import time
from pathlib import Path

ETL = Path(__file__).resolve().parent
sys.path.insert(0, str(ETL.parent / "aws" / "monitor"))
import migration_monitor as mm   # noqa: E402  (reuses the AWS facade: SSM, timeouts, secret handling on the box)
import ehr_mrn                   # noqa: E402  (EHR MRN crosswalk file: validation + load script, same code on the box)

CLIENTS = {  # client -> settings (no secrets)
    "oregano": {"stack": "slh-migration-oregano-athenapm-to-athenaone", "src_db": "athenapm_oregano",
                "work_db": "oregano_migration", "record_category": "Legacy Patient ID", "s3": mm.client_box.data_root("oregano") + "extracts/",
                "ehr_record_category": "Legacy EHR ID",                                # athena custom field for the EHR MRN
                "ehr_mrn_file": mm.client_box.data_root("oregano") + "inbound/ehr_mrn_crosswalk.csv"},
}
STEPS = [  # (number, name, sql file or None for generated, database)
    ("00", "00_init", "00_init.sql", "master"),
    ("05", "05_rules", "05_rules.sql", None),
    ("10", "10_src", "10_src_views.sql", None),
    ("20", "20_ref", "20_ref.sql", None),
    ("21", "21_ref_load", None, None),
    ("22", "22_ehr_mrn_load", None, None),
    ("30", "30_xform_patient", "30_xform_patient.sql", None),
    ("31", "31_xform_policy", "31_xform_policy.sql", None),
    ("32", "32_xform_appointment", "32_xform_appointment.sql", None),
    ("33", "33_xform_encounter", "33_xform_encounter.sql", None),
    ("34", "34_xform_provider", "34_xform_provider.sql", None),
    ("35", "35_issues", "35_issues.sql", None),
    ("36", "36_xform_crn", "36_xform_crn.sql", None),
    ("40", "40_dq", "40_dq.sql", None),
    ("50", "50_out", "50_out_views.sql", None),
    ("55", "55_export", None, None),
    ("60", "60_recon", "60_recon.sql", None),
]
OUT_FILES = [("out.demographicsmatch", "demographicsmatch.csv"), ("out.patientinsurance", "patientinsurance.csv"),
             ("out.appointment_future", "appointment_future.csv"), ("out.appointment_history", "appointment_history.csv"),
             ("out.encounter_history", "encounter_history.csv"), ("out.provider_worksheet", "provider_worksheet.csv"),
             ("out.clientrecordnumber", "clientrecordnumber.csv")]
RAW_FILES = [  # INPUT as read from PM, before any rule: compare with the outputs
    ("src.patient", "raw/patient.csv"), ("src.policy", "raw/policy.csv"), ("src.appointment", "raw/appointment.csv"),
    ("src.visit", "raw/encounter.csv"), ("src.visit_diag", "raw/encounter_diagnosis.csv"),
    ("src.visit_proc", "raw/encounter_procedure.csv"), ("src.provider", "raw/provider.csv")]
ALL_APPOINTMENTS_FROM = "1900-01-01"   # cut-off that keeps every appointment (past + future)
SQLCMD ="/opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -b -I"
DB_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


# Box-side converter: sqlcmd output (unit-separated, NULL for empty) -> RFC 4180 CSV. Quotes only values that need it
# (comma, quote, line break), empty values stay empty, and a row with the wrong number of columns fails the export.
TO_CSV = r"""import csv, sys
src, dst = sys.argv[1], sys.argv[2]
n, width = 0, None
with open(src, encoding="utf-8", newline="\n") as f, open(dst, "w", encoding="utf-8", newline="") as o:
    w = csv.writer(o, lineterminator="\r\n")
    for line in f:
        vals = line.rstrip("\r\n").split("\x1f")
        if width is None:
            width = len(vals)
        else:
            if len(vals) != width:
                sys.exit(f"CSV FAILED: data row {n + 1} has {len(vals)} columns, header has {width}")
            vals = ["" if v == "NULL" else v for v in vals]
            n += 1
        w.writerow(vals)
print(f"ROWS={n}")
"""


def raw_select(view: str) -> str:
    """SELECT * from an input view, one record per line: text columns become nvarchar(4000) (sqlcmd cuts max types at 256
    chars) with CR/LF/tab -> space so a record cannot split. Values are otherwise exactly as read from PM."""
    clean = ("'REPLACE(REPLACE(REPLACE(CAST(' + QUOTENAME(c.name) + ' AS nvarchar(4000)), CHAR(13), '' ''), "
             "CHAR(10), '' ''), CHAR(9), '' '') AS ' + QUOTENAME(c.name)")
    return ("SET NOCOUNT ON;\nDECLARE @cols nvarchar(max) = (SELECT STRING_AGG(CAST(CASE WHEN t.name IN "
            f"('varchar','nvarchar','char','nchar','text','ntext') THEN {clean} ELSE QUOTENAME(c.name) END AS nvarchar(max)), ', ') "
            "WITHIN GROUP (ORDER BY c.column_id) FROM sys.columns c JOIN sys.types t ON t.user_type_id = c.user_type_id "
            f"WHERE c.object_id = OBJECT_ID('{view}'));\nEXEC (N'SELECT ' + @cols + N' FROM {view};');")


def src_db_name(value: str) -> str:
    """--src-db: a plain database name (it is written into every step's SQL as $(SRC_DB))."""
    if not DB_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("a plain database name: letters, digits and _, not starting with a digit")
    return value


def step_vars(cfg: dict, src_db: str | None, from_date: str, xw_blocking: bool, today: str) -> dict[str, str]:
    """The sqlcmd variables given to every step; src_db None = the client's restored source database."""
    return {"WORK_DB": cfg["work_db"], "SRC_DB": cfg["src_db"] if src_db is None else src_db_name(src_db), "RUN_ID": "0",
            "RECORD_CATEGORY": cfg["record_category"], "FROM_DATE": from_date,
            "EHR_RECORD_CATEGORY": cfg["ehr_record_category"],
            "XW_BLOCKING": "1" if xw_blocking else "0",
            "TODAY": today}                                  # future appointments = on/after the run date


def scrub(text: str) -> str:
    """Error text may quote a data value (e.g. 'Truncated value: ...'); drop quoted values before printing/storing."""
    text = re.sub(r"(Truncated value|value)\s*'[^']*'", r"\1 '<hidden>'", text)
    return text[-1500:]


class Runner:
    def __init__(self, client: str, from_date: str, xw_blocking: bool, src_db: str | None = None) -> None:
        self.cfg, self.client = CLIENTS[client], client
        self.vars = step_vars(self.cfg, src_db, from_date, xw_blocking, time.strftime("%Y-%m-%d"))
        self.aws = mm.AwsFacade()
        outputs, _ = self.aws.stack(self.cfg["stack"])
        self.iid = outputs["InstanceId"]

    # --- box execution
    def sql(self, body: str, db: str | None = None, wait_s: int = 900, unit_sep: bool = False,
            full: bool = False) -> tuple[int, str]:
        """Run SQL on the box. Columns separated by '|' (or the unit separator \\x1f when values may contain '|').
        full=True returns the whole result (gzip+base64 through SSM's ~24k limit) instead of the last 4000 chars."""
        v = " ".join(f'-v {k}="{val}"' for k, val in self.vars.items())
        sep = "\"$(printf '\\037')\"" if unit_sep else '"|"'
        tmp = f"/tmp/etl-{int(time.time() * 1000)}"
        if full:   # keep the compressed result on the box; fetched below in SSM-sized chunks, then deleted
            show = f'gzip -9 < {tmp}.out | base64 -w0 > {tmp}.b64; echo "@@RC=$rc @@LEN=$(stat -c %s {tmp}.b64)"'
        else:
            show = f'echo "@@RC=$rc"; tail -c 4000 {tmp}.out'
        script = (mm.sql_upload(body) + mm.SA_ENV + "; " +
                  f'{SQLCMD} -d {db or self.cfg["work_db"]} {v} -i "$Q" -h -1 -W -s {sep} -f o:65001 > {tmp}.out 2>&1; rc=$?; '
                  f'rm -f "$Q"; unset SQLCMDPASSWORD; {show}; rm -f {tmp}.out')
        out, err = self.aws.run(self.iid, script, wait_s, f"etl {self.client}")
        m = re.search(r"@@RC=(\d+)", out)
        if not m:
            return 1, scrub(out + err)
        rc = int(m.group(1))
        if not full:
            return rc, out[m.end():].strip()
        total = int(re.search(r"@@LEN=(\d+)", out).group(1))
        chunk, parts = 20000, []
        try:
            for off in range(0, total, chunk):
                piece, _ = self.aws.run(self.iid, f"tail -c +{off + 1} {tmp}.b64 | head -c {chunk}", 60, f"etl {self.client} fetch")
                parts.append(piece.strip())
        finally:
            self.aws.run(self.iid, f"rm -f {tmp}.b64", 30, f"etl {self.client} cleanup")
        text, cut = mm.decode_payload("".join(parts))
        return rc, text.strip() + ("\n(output truncated)" if cut else "")

    # --- crosswalk editor + record inspector (used by the monitor app's ETL tab)
    XW_SOURCES = {  # crosswalk -> SQL of (pm value) from the included processed records
        "department": "SELECT primary_department_src v FROM xform.patient WHERE include_flag = 1 UNION ALL "
                      "SELECT department_src FROM xform.appointment WHERE include_flag = 1 UNION ALL "
                      "SELECT department_src FROM xform.encounter WHERE include_flag = 1",
        "provider": "SELECT usual_provider_src v FROM xform.patient WHERE include_flag = 1 UNION ALL "
                    "SELECT provider_name_src FROM xform.appointment WHERE include_flag = 1 UNION ALL "
                    "SELECT rendering_provider_src FROM xform.encounter WHERE include_flag = 1",
        "appt_type": "SELECT appointment_type_src v FROM xform.appointment WHERE include_flag = 1",
        "carrier_package": "SELECT carrier_package_src v FROM xform.policy WHERE include_flag = 1",
        "race": "SELECT race_src v FROM xform.patient WHERE include_flag = 1 UNION ALL SELECT race2_src FROM xform.patient "
                "WHERE include_flag = 1 UNION ALL SELECT race3_src FROM xform.patient WHERE include_flag = 1",
        "ethnicity": "SELECT ethnicity_1_src v FROM xform.patient WHERE include_flag = 1",
        "language": "SELECT primary_language_src v FROM xform.patient WHERE include_flag = 1",
        "referral_source": "SELECT referral_source_src v FROM xform.patient WHERE include_flag = 1",
    }
    INSPECT = {  # entity -> (table, key column the user types, label)
        "patient": ("xform.patient", "client_record_number", "PM PatientId (Client Record Number)"),
        "policy": ("xform.policy", "patient_insurance_id", "PM PatientInsuranceId"),
        "appointment": ("xform.appointment", "appointments_id", "PM AppointmentsId"),
        "encounter": ("xform.encounter", "patient_visit_id", "PM PatientVisitId"),
    }

    def crosswalk_values(self, xw: str) -> list[tuple[str, int]]:
        """(PM value, records using it) for a crosswalk - lookup/organisation names, no patient data."""
        q = (f"SET NOCOUNT ON; SELECT LTRIM(RTRIM(v)), COUNT(*) FROM ({self.XW_SOURCES[xw]}) s "
             "WHERE NULLIF(LTRIM(RTRIM(v)), '') IS NOT NULL GROUP BY LTRIM(RTRIM(v)) ORDER BY COUNT(*) DESC;")
        rc, out = self.sql(q, wait_s=180, unit_sep=True, full=True)
        if rc:
            raise RuntimeError(scrub(out))
        rows = []
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 2 and parts[1].strip().isdigit():
                rows.append((parts[0].strip(), int(parts[1])))
        return rows

    def inspect(self, entity: str, key: str) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
        """One processed record: [(column, value)] and its issues [(field, rule, outcome)]. Shown in the app only."""
        table, col, _label = self.INSPECT[entity]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", key):
            raise ValueError("key: letters, digits, - and _ only")
        lit = key if col != "client_record_number" else f"'{key}'"
        q = (f"SET NOCOUNT ON; SELECT TOP 1 * FROM {table} WHERE {col} = {lit};\n"
             f"SELECT 'ISSUE', field, rule_id, outcome FROM xform.issue WHERE entity = '{entity}' AND record_key = "
             f"(SELECT TOP 1 {'patient_profile_id' if entity == 'patient' else col} FROM {table} WHERE {col} = {lit});")
        rc, out = self.sql(q, wait_s=120, unit_sep=True, full=True)
        if rc:
            raise RuntimeError(scrub(out))
        rc2, cols_out = self.sql(f"SET NOCOUNT ON; SELECT c.name FROM sys.columns c WHERE c.object_id = OBJECT_ID('{table}') "
                                 "ORDER BY c.column_id;", wait_s=60, full=True)
        names = [l.strip() for l in cols_out.splitlines() if l.strip()]
        lines = [l for l in out.splitlines() if l.strip()]
        issues = [tuple(x.strip() for x in l.split("\x1f")[1:4]) for l in lines if l.startswith("ISSUE\x1f")]
        record = next((l for l in lines if not l.startswith("ISSUE\x1f")), None)
        if record is None:
            return [], issues
        vals = ["" if v.strip() == "NULL" else v.strip() for v in record.split("\x1f")]
        return list(zip(names, vals)), issues

    def step_sql(self, name: str) -> str:
        if name == "21_ref_load":
            return ref_load_sql(ETL / "ref" / self.client)
        file = next(f for _n, s, f, _d in STEPS if s == name)
        return (ETL / "sql" / file).read_text(encoding="utf-8")

    def log(self, name: str, status: str, message: str = "") -> None:
        msg = message.replace("'", "''")[:1900]
        self.sql(f"UPDATE etl.step SET status = '{status}', finished_at = SYSUTCDATETIME(), message = NULLIF('{msg}', '') "
                 f"WHERE run_id = $(RUN_ID) AND step = '{name}';", wait_s=60)

    # --- steps
    def load_ehr_mrn(self) -> tuple[int, str]:
        """Step 22: reload ref.ehr_mrn from the EHR MRN crosswalk file in S3. The file is validated and turned into SQL ON
        THE BOX by etl/ehr_mrn.py (same code as the laptop check); temp files are private and deleted. No file = an empty
        table (DQ-13 warns), not a failure, so runs before the EHR export still work. Prints counts only."""
        src, tmp = self.cfg["ehr_mrn_file"], f"/tmp/etl-ehr-{int(time.time() * 1000)}"
        code = shlex.quote((ETL / "ehr_mrn.py").read_text(encoding="utf-8"))
        script = (f"umask 077; if aws s3 ls {src} >/dev/null 2>&1; then "
                  f"aws s3 cp --only-show-errors {src} {tmp}.csv && python3 -c {code} {tmp}.csv {tmp}.sql > {tmp}.res 2>&1; "
                  f"rc=$?; else printf 'SET NOCOUNT ON;\\nTRUNCATE TABLE ref.ehr_mrn;\\n' > {tmp}.sql; "
                  f"echo 'FILE=missing ROWS=0' > {tmp}.res; rc=0; fi; "
                  f"if [ $rc -eq 0 ]; then {mm.SA_ENV}; {SQLCMD} -d {self.cfg['work_db']} -i {tmp}.sql > {tmp}.out 2>&1; rc=$?; "
                  f"unset SQLCMDPASSWORD; fi; "
                  f'echo "@@RC=$rc $(cat {tmp}.res 2>/dev/null)"; [ $rc -eq 0 ] || tail -c 1500 {tmp}.out 2>/dev/null; '
                  f"rm -f {tmp}.csv {tmp}.sql {tmp}.res {tmp}.out")
        out, err = self.aws.run(self.iid, script, 900, f"etl {self.client} load ehr mrn")
        m = re.search(r"@@RC=(\d+) ?(.*)", out)
        if not m:
            return 1, scrub(out + err)
        if int(m[1]) == 0:                                  # rows_out = what is actually in the table
            self.sql("UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM ref.ehr_mrn) "
                     "WHERE run_id = $(RUN_ID) AND step = '22_ehr_mrn_load';", wait_s=60)
        print(f"      {m[2].strip()}")
        return int(m[1]), scrub(m[2] + " " + out[m.end():])

    def export(self) -> str:
        run = self.vars["RUN_ID"]
        lines = []
        for view, path in RAW_FILES + OUT_FILES:
            sub, file = (f"/{path.rsplit('/', 1)[0]}", path.rsplit("/", 1)[1]) if "/" in path else ("", path)
            query = raw_select(view) if view.startswith("src.") else f"SET NOCOUNT ON;\nSELECT * FROM {view};"
            folder, s3 = f"/data/extracts/run_{run}{sub}", f"{self.cfg['s3']}run_{run}{sub}/{file}"
            tmp = f"{file}.u"                     # sqlcmd result, unit-separated; converted to CSV, then deleted
            script = (mm.sql_upload(query) +
                      f"sudo {mm.BOX_DIR}/run-extract.sh {self.cfg['work_db']} \"$Q\" {folder} {tmp} \"$(printf '\\037')\" "
                      f"&& python3 -c {shlex.quote(TO_CSV)} {folder}/{tmp} {folder}/{file} > /tmp/etl-csv.out "
                      f"&& chmod 640 {folder}/{file} && aws s3 cp --only-show-errors {folder}/{file} {s3} "
                      f"&& echo \"RESULT $(cat /tmp/etl-csv.out) file={folder}/{file} s3={s3}\"; "
                      f"rm -f \"$Q\" {folder}/{tmp} /tmp/etl-csv.out")
            out, err = self.aws.run(self.iid, script, 900, f"etl {self.client} export {file}")
            result = next((l for l in out.splitlines() if l.startswith("RESULT ROWS=")), None)   # CSV written + copied
            if not result:
                raise RuntimeError(scrub(out + err))
            lines.append(result)
            print(f"      {result}")
        return "; ".join(lines)

    def run(self, from_step: str, export: bool, on_step=None) -> int:
        """on_step(step, status, seconds, detail) is called for each step (status: running | succeeded | failed)."""
        notify = on_step or (lambda *_a: None)
        t_all = time.time()
        rc, out = self.sql(self.step_sql("00_init"), db="master", wait_s=300)           # always ensure objects exist
        if rc:
            print("00_init failed:", scrub(out)); return 1
        rc, out = self.sql(f"SET NOCOUNT ON; INSERT etl.run (client, note) OUTPUT inserted.run_id "
                           f"VALUES ('{self.client}', 'from step {from_step}{'' if export else ', no export'}');", wait_s=60)
        self.vars["RUN_ID"] = re.findall(r"^\s*(\d+)\s*$", out, re.M)[-1]
        print(f"run {self.vars['RUN_ID']} on {self.iid}  ({self.vars['SRC_DB']} -> {self.cfg['work_db']})")
        for num, name, _f, db in STEPS:
            if num == "00" or num < from_step or (name == "55_export" and not export):
                continue
            t0 = time.time()
            print(f"  {name:<22}", end="", flush=True)
            notify(name, "running", 0, "")
            self.sql(f"INSERT etl.step (run_id, step) VALUES ($(RUN_ID), '{name}');", wait_s=60)
            try:
                if name == "22_ehr_mrn_load":
                    rc, out = self.load_ehr_mrn()
                elif name == "55_export":
                    detail = self.export()
                    self.sql(f"UPDATE etl.step SET rows_out = {len(RAW_FILES + OUT_FILES)} WHERE run_id = $(RUN_ID) AND step = '{name}';", wait_s=60)
                    rc, out = 0, detail
                else:
                    rc, out = self.sql(self.step_sql(name), db=db)
            except Exception as e:  # SSM / AWS failure
                rc, out = 1, f"{type(e).__name__}: {e}"
            if rc:
                self.log(name, "failed", scrub(out))
                self.sql("UPDATE etl.run SET status = 'failed', finished_at = SYSUTCDATETIME() WHERE run_id = $(RUN_ID);", wait_s=60)
                print(f"FAILED after {time.time() - t0:.0f} s\n{scrub(out)}")
                notify(name, "failed", time.time() - t0, scrub(out))
                self.summary()
                return 1
            self.log(name, "succeeded")
            print(f"ok   {time.time() - t0:5.0f} s")
            notify(name, "succeeded", time.time() - t0, "")
        self.sql("UPDATE etl.run SET status = 'succeeded', finished_at = SYSUTCDATETIME() WHERE run_id = $(RUN_ID);", wait_s=60)
        print(f"run {self.vars['RUN_ID']} succeeded in {time.time() - t_all:.0f} s")
        self.summary()
        return 0

    def summary(self) -> None:
        data = self.summary_data()
        if "error" in data:
            print("\n(summary query failed:", data["error"], ")")
            return
        for title, rows in data.items():
            if rows:
                print(f"\n{title}:")
                for r in rows:
                    print("   " + "  ".join(r))

    def latest_run(self, finished: bool = False) -> str | None:
        """Newest run id; finished=True skips runs still in progress (their results are incomplete)."""
        where = "WHERE status <> 'running' " if finished else ""
        rc, out = self.sql(f"SET NOCOUNT ON; SELECT TOP 1 run_id FROM etl.run {where}ORDER BY run_id DESC;", wait_s=60)
        ids = re.findall(r"^\s*(\d+)\s*$", out, re.M) if rc == 0 else []
        return ids[-1] if ids else None

    def summary_data(self) -> dict:
        """Counts only, per section: {'Steps': [...], 'Reconciliation': [...], 'Data quality': [...], 'Rule statistics': [...],
        'Runs': [...]} - each row a list of strings. {'error': text} when the query fails."""
        q = ("SET NOCOUNT ON;\n"
             "SELECT TOP 10 'RUN', CAST(run_id AS varchar(10)), status, CONVERT(varchar(16), started_at, 120), ISNULL(note, '')"
             " FROM etl.run ORDER BY run_id DESC;\n"
             "SELECT 'STEP', step, status, ISNULL(CAST(rows_out AS varchar(20)), ''),"
             " CAST(DATEDIFF(second, started_at, ISNULL(finished_at, SYSUTCDATETIME())) AS varchar(10))"
             " FROM etl.step WHERE run_id = $(RUN_ID) ORDER BY step;\n"
             "SELECT 'RECON', entity, source_rows, included_rows, excluded_rows, output_rows,"
             " CASE balanced WHEN 1 THEN 'balanced' ELSE 'NOT BALANCED' END FROM etl.recon WHERE run_id = $(RUN_ID);\n"
             "SELECT 'DQ', check_id, description, actual, CASE WHEN passed = 1 THEN 'pass' WHEN blocking = 1 THEN 'FAIL (blocking)'"
             " ELSE 'warning' END FROM etl.dq_result WHERE run_id = $(RUN_ID) ORDER BY check_id;\n"
             "SELECT 'RULE', entity, field, rule_id, outcome, records FROM etl.rule_stat"
             " WHERE run_id = $(RUN_ID) ORDER BY entity, field, records DESC;")
        rc, out = self.sql(q, wait_s=120, full=True)
        if rc:
            return {"error": scrub(out)}
        sections = {"STEP": "Steps", "RECON": "Reconciliation", "DQ": "Data quality", "RULE": "Rule statistics", "RUN": "Runs"}
        return {title: [[x.strip() for x in l.split("|")[1:]] for l in out.splitlines() if l.startswith(key + "|")]
                for key, title in sections.items()}


def ref_load_sql(folder: Path) -> str:
    """etl/ref/<client>/<crosswalk>.csv (pm_value, athena_value, notes) -> TRUNCATE + INSERT into ref.crosswalk."""
    def lit(s: str) -> str:
        s = (s or "").strip()
        return "NULL" if not s else "N'" + s.replace("'", "''") + "'"
    stmts, seen = ["TRUNCATE TABLE ref.crosswalk;"], set()
    for f in sorted(folder.glob("*.csv")):
        for row in csv.DictReader(f.open(encoding="utf-8-sig")):
            key = (f.stem, (row.get("pm_value") or "").strip())
            if not key[1]:
                continue
            if key in seen:
                raise ValueError(f"{f.name}: duplicate pm_value '{key[1]}'")
            seen.add(key)
            stmts.append(f"INSERT ref.crosswalk (xw, pm_value, athena_value, notes) VALUES ('{f.stem}', {lit(key[1])}, "
                         f"{lit(row.get('athena_value'))}, {lit(row.get('notes'))});")
    stmts.append(f"UPDATE etl.step SET rows_out = {len(seen)} WHERE run_id = $(RUN_ID) AND step = '21_ref_load';")
    return "\n".join(stmts)


def upload_ehr_mrn(client: str, path: Path) -> int:
    """Validate the EHR MRN crosswalk export locally (counts only) and upload it to the client's inbound S3 location,
    replacing any previous file. Nothing is loaded until the next run from step 22."""
    try:
        _rows, stats = ehr_mrn.parse(path)
    except (ehr_mrn.CrosswalkFileError, UnicodeDecodeError, csv.Error) as e:
        print(f"EHR MRN file rejected: {e}")
        return 1
    print("EHR MRN file:", ehr_mrn.summary(stats))
    if not stats["rows"]:
        print("No usable rows - not uploaded.")
        return 1
    dest = CLIENTS[client]["ehr_mrn_file"]
    bucket, key = dest[len("s3://"):].split("/", 1)
    mm.AwsFacade().s3.upload_file(str(path), bucket, key, ExtraArgs={"ServerSideEncryption": "AES256"})
    print(f"uploaded to {dest}")
    print(f"next: python etl/run_etl.py {client} --from-step 22")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("client", choices=sorted(CLIENTS))
    ap.add_argument("--from-step", default="00", help="first step number to run (e.g. 30)")
    ap.add_argument("--no-export", action="store_true", help="build and check, write no files")
    ap.add_argument("--from-date", default=ALL_APPOINTMENTS_FROM,
                    help="only appointments on/after this date (YYYY-MM-DD); default: all appointments, past + future")
    ap.add_argument("--go-live", action="store_true", help="unmapped crosswalk values become blocking")
    ap.add_argument("--src-db", metavar="NAME", type=src_db_name,
                    help="source database to read (default: the client's src_db, e.g. athenapm_oregano; "
                         "oregano_stage = the sync staging database)")
    ap.add_argument("--upload-ehr-mrn", metavar="CSV", type=Path,
                    help="validate + upload the EHR MRN crosswalk export (sql/tools/ehr_mrn_export.sql), then exit")
    a = ap.parse_args()
    if a.upload_ehr_mrn:
        return upload_ehr_mrn(a.client, a.upload_ehr_mrn)
    return Runner(a.client, a.from_date, a.go_live, a.src_db).run(a.from_step.zfill(2), not a.no_export)


if __name__ == "__main__":
    sys.exit(main())
