"""etl/sql/stage/20_appt_clinical_link.sql: the PM appointment <-> EHR clinical entry links in the sync staging database.
Text-level tests (no SQL Server): one transaction, rebuild by construction, every EHR output handled or listed as skipped
with columns that exist in its signed-off query, a counts-only result. The rule itself runs in the docker tests against a
local SQL Server 2022 container with synthetic rows (skipped unless python-tds is installed and OREGON_SYNC_TEST_MSSQL_*
point at the container):
   docker run -d -p 14330:1433 -e ACCEPT_EULA=Y -e MSSQL_SA_PASSWORD=<pw> mcr.microsoft.com/mssql/server:2022-latest
   set OREGON_SYNC_TEST_MSSQL_HOST=localhost & set OREGON_SYNC_TEST_MSSQL_PORT=14330
   set OREGON_SYNC_TEST_MSSQL_USER=sa & set OREGON_SYNC_TEST_MSSQL_PASSWORD=<pw>
   python -m pytest etl/tests/test_appt_link.py -q"""
from __future__ import annotations

import os
import re
import secrets
import sys
from pathlib import Path

import pytest

from oregon_sync.controller import stage_schema

REPO = Path(__file__).resolve().parents[2]
LINK = REPO / "etl" / "sql" / "stage" / "20_appt_clinical_link.sql"
INIT = REPO / "etl" / "sql" / "stage" / "00_stage_init.sql"
QUERIES = REPO / "sql" / "oregon_migration_queries" / "3_ehr_extract"


def sql_text() -> str:
    return LINK.read_text(encoding="utf-8")


def code() -> str:
    """The script without comments."""
    text = re.sub(r"/\*.*?\*/", "", sql_text(), flags=re.S)
    return re.sub(r"--[^\n]*", "", text)


def header_comment() -> str:
    return re.match(r"\s*/\*(.*?)\*/", sql_text(), re.S).group(1)


def ehr_jobs() -> list[dict]:
    sys.path.insert(0, str(REPO / "ehr_bridge"))
    try:
        import clinical_extract
    finally:
        sys.path.pop(0)
    return clinical_extract.query_jobs(sorted(QUERIES.glob("EHR_S0*.sql")))


def entry_inserts() -> dict[str, tuple[str, list[str]]]:
    """staging table -> (segment code, the columns the script reads from it)."""
    found = {}
    for seg, cols, table in re.findall(r"INSERT #entry[^\n]*\n?\s*SELECT '(S\d\d)', (.*?)\s+FROM ehr\.(\w+);", code(), re.S):
        names = re.sub(r"N'[^']*'|\bCONCAT\b|\bNULL\b", "", cols)              # literals and functions are not columns
        found[table] = (seg, re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", names))
    return found


def query_columns(job_sql: str) -> set[str]:
    """Staging column names of a query's output: quoted athena headers through the loader's identifier rule, unquoted
    aliases lower case (as the extractor writes them), plus src_ columns selected without an alias."""
    quoted = {stage_schema.ehr_identifier(a) for a in re.findall(r'AS "([^"]+)"', job_sql)}
    plain = {a.lower() for a in re.findall(r"\bAS\s+([A-Za-z_]\w*)", job_sql)}
    bare = set(re.findall(r"\.(src_\w+)\b", job_sql))
    return quoted | plain | bare


# ---- text level -----------------------------------------------------------------------------------------------------------

def test_the_link_table_is_rebuilt_in_one_transaction():
    text = code()
    assert text.count("BEGIN TRANSACTION") == 1 and text.count("COMMIT TRANSACTION") == 1
    body = text[text.index("BEGIN TRANSACTION"):text.index("COMMIT TRANSACTION")]
    delete, insert = body.index("DELETE FROM stage.appt_clinical_link;"), body.index("INSERT stage.appt_clinical_link")
    assert delete < insert                                      # delete everything, then insert: a re-run rebuilds
    assert "SET XACT_ABORT ON;" in text and "$(STAGE_DB)" in text
    writes = r"(?i)\b(UPDATE|DELETE\s+FROM|INSERT(\s+INTO)?|TRUNCATE\s+TABLE|DROP\s+TABLE|ALTER\s+TABLE)\s+ehr\."
    assert re.search(writes, text) is None                      # the EHR rows are only read


def test_every_ehr_output_is_linked_or_listed_as_skipped():
    inserts = entry_inserts()
    skipped = header_comment()[header_comment().index("Skipped"):]
    for job in ehr_jobs():
        table = stage_schema.ehr_table(job["key"])
        assert (table in inserts) != (job["key"] in skipped), job["key"]
    assert "S10" in skipped                                     # not extracted at all
    assert sorted(seg for seg, _ in inserts.values()) == [f"S0{n}" for n in range(1, 10)]


def test_linked_segments_read_columns_their_signed_off_query_outputs():
    jobs = {stage_schema.ehr_table(j["key"]): j for j in ehr_jobs()}
    for table, (segment, columns) in entry_inserts().items():
        available = query_columns(jobs[table]["sql"])
        assert "Client_Record_Number_1" in columns, table
        assert set(columns) <= available, (table, set(columns) - available)
        assert jobs[table]["key"][4:7] == segment, table                       # EHR_S01_... -> 'S01'
        assert segment in header_comment(), segment


NOTE_SEGMENTS = ("S01", "S02", "S03", "S04", "S05")


def test_s01_to_s05_take_date_and_location_from_the_note_they_were_entered_in():
    inserts = {seg: cols for seg, cols in entry_inserts().values()}
    for segment in NOTE_SEGMENTS:
        assert inserts[segment][1:] == ["Client_Record_Number_1", "src_entered_in_document"], segment   # no own date
    assert inserts["S09"] == ["src_document_id", "Client_Record_Number_1", "Document_Date_Time", "Department"]
    text = code()
    assert "src_db_created" not in text and "Start_Date" not in text
    assert "n.note_id = LTRIM(RTRIM(e.note_id)) AND n.pm_patient_id = LTRIM(RTRIM(e.pm_patient_id))" in text
    assert "e.segment IN ('S01', 'S02', 'S03', 'S04', 'S05') AND e.note_found = 0 THEN 'no_note'" in text
    assert "no_note" in header_comment()


def test_the_link_runs_after_staging_independently_of_the_etl_in_script_and_runbook():
    assert "independent of the ETL" in header_comment() and "before\n   the ETL" not in header_comment()
    runbook = (REPO / "etl" / "RUNBOOK.md").read_text(encoding="utf-8")
    assert "20_appt_clinical_link.sql" in runbook and "independent of the ETL" in runbook


def test_dates_are_converted_safely_with_the_query_output_style():
    text = code()
    assert "TRY_CONVERT(date, LEFT(n.date_text, 10), 101)" in text   # 'MM/DD/YYYY[ HH24:MI]' from Oracle TO_CHAR
    assert re.search(r"(?<!TRY_)CONVERT\(", text) is None and "CAST(e." not in text
    assert "MM/DD/YYYY" in header_comment()


def test_the_rule_counts_only_patient_appointments_that_are_not_cancelled():
    text = code()
    assert "a.ApptKind = 1" in text and "ISNULL(a.Canceled, 0) = 0" in text
    assert "HAVING COUNT(*) = 1" in text                        # a PM PatientId on two profiles links nothing
    for outcome in ("same_day", "same_day_location", "ambiguous", "no_appointment", "no_note", "no_date", "unparseable_date"):
        assert f"'{outcome}'" in text, outcome


def test_the_script_returns_counts_only():
    text = code()
    assert re.search(r"SELECT\s+\*", text) is None
    final = text[text.rindex("SELECT"):]
    select_list = final[:final.index("FROM")]
    items = [i.strip() for i in re.split(r",\s*(?![^()]*\))", select_list.removeprefix("SELECT"))]
    assert items[0] == "s.segment"
    assert all(re.fullmatch(r"(COUNT|SUM)\(.*\) AS \w+", i, re.S) for i in items[1:]), items
    assert len(items) == 10


# ---- against SQL Server (docker) -------------------------------------------------------------------------------------------

ENV = {k: os.environ.get(f"OREGON_SYNC_TEST_MSSQL_{k}") for k in ("HOST", "PORT", "USER", "PASSWORD")}
docker = pytest.mark.docker


def _batches(text: str, stage_db: str) -> list[str]:
    text = text.replace("$(STAGE_DB)", stage_db)
    return [b for b in re.split(r"^\s*GO\s*$", text, flags=re.M) if b.strip()]


@pytest.fixture
def stage_db():
    if not all(ENV.values()):
        pytest.skip("OREGON_SYNC_TEST_MSSQL_HOST/PORT/USER/PASSWORD not set")
    pytds = pytest.importorskip("pytds")
    name = f"oregon_link_test_{secrets.token_hex(4)}"
    conn = pytds.connect(ENV["HOST"], port=int(ENV["PORT"]), user=ENV["USER"], password=ENV["PASSWORD"], autocommit=True,
                         login_timeout=15, timeout=120)
    cur = conn.cursor()
    try:
        for batch in _batches(INIT.read_text(encoding="utf-8"), name):
            cur.execute(batch)
        cur.execute(f"USE [{name}]")
        for ddl in (
            "CREATE TABLE dbo.PatientProfile (PatientProfileId int PRIMARY KEY, PatientId varchar(20))",
            "CREATE TABLE dbo.DoctorFacility (DoctorFacilityId int PRIMARY KEY, ListName varchar(60))",
            "CREATE TABLE dbo.Appointments (AppointmentsId int PRIMARY KEY, OwnerId int, ApptKind int, Canceled smallint, "
            "ApptStart datetime, FacilityId int)",
            "CREATE TABLE ehr.ehr_s01_problems (Client_Record_Number_1 nvarchar(max), src_problem_id nvarchar(max), "
            "src_entered_in_document nvarchar(max))",
            "CREATE TABLE ehr.ehr_s09_documents_index (Client_Record_Number_1 nvarchar(max), src_document_id nvarchar(max), "
            "Document_Date_Time nvarchar(max), Department nvarchar(max))",
            "CREATE TABLE ehr.ehr_s06_social_history_a (Client_Record_Number_1 nvarchar(max), src_obs_id nvarchar(max), "
            "Note_Date nvarchar(max))",
            "INSERT dbo.PatientProfile VALUES (1001, 'T1001'), (1002, 'T1002')",
            "INSERT dbo.DoctorFacility VALUES (1, 'NEURO NORTH'), (2, 'NEURO SOUTH')",
        ):
            cur.execute(ddl)
        yield conn, cur, name
    finally:
        cur.execute("USE master")
        cur.execute(f"IF DB_ID(N'{name}') IS NOT NULL BEGIN ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                    f"DROP DATABASE [{name}]; END")
        conn.close()


def run_link(cur, name: str) -> dict[str, tuple]:
    rows = []
    for batch in _batches(sql_text(), name):
        cur.execute(batch)
        while True:
            if cur.description:
                rows = cur.fetchall()
            if not cur.nextset():
                break
    return {r[0]: tuple(r[1:]) for r in rows}


def links(cur) -> list[tuple]:
    cur.execute("SELECT appointments_id, segment, src_record_id, link_rule FROM stage.appt_clinical_link "
                "ORDER BY segment, src_record_id")
    return [tuple(r) for r in cur.fetchall()]


# counts per segment: rows, same_day, same_day_location, ambiguous, no_appointment, no_note, no_date, unparseable_date,
# no_record_id

@docker
def test_single_same_day_appointment_links(stage_db):
    _, cur, name = stage_db
    cur.execute("INSERT dbo.Appointments VALUES (5001, 1001, 1, 0, '2026-01-15T09:00', 1), "
                "(5002, 1001, 1, 1, '2026-01-15T11:00', 2), (5003, 1001, 2, 0, '2026-01-15T12:00', 2)")  # cancelled, block
    cur.execute("INSERT ehr.ehr_s09_documents_index VALUES ('T1001', 'D1', '01/15/2026 09:12', NULL)")
    cur.execute("INSERT ehr.ehr_s01_problems VALUES ('T1001', '7001', 'D1')")                 # entered in note D1
    counts = run_link(cur, name)
    assert links(cur) == [(5001, "S01", "7001", "same_day"), (5001, "S09", "D1", "same_day")]
    assert counts["S01"] == (1, 1, 0, 0, 0, 0, 0, 0, 0)


@docker
@pytest.mark.parametrize("location,expected", [
    (None, []),
    ("NEURO SOUTH", [(5012, "S01", "7002", "same_day_location"), (5012, "S09", "D2", "same_day_location")]),
])
def test_two_appointments_same_day_no_link_unless_location_decides(stage_db, location, expected):
    _, cur, name = stage_db
    cur.execute("INSERT dbo.Appointments VALUES (5011, 1002, 1, 0, '2026-02-01T09:00', 1), "
                "(5012, 1002, 1, NULL, '2026-02-01T14:00', 2)")
    cur.execute("INSERT ehr.ehr_s09_documents_index VALUES ('T1002', 'D2', '02/01/2026 10:00', %s)", (location,))
    cur.execute("INSERT ehr.ehr_s01_problems VALUES ('T1002', '7002', 'D2')")
    counts = run_link(cur, name)
    assert links(cur) == expected
    assert counts["S01"][1:4] == ((0, 1, 0) if location else (0, 0, 1))


@docker
def test_unlinked_entry_kept_patient_level(stage_db):
    _, cur, name = stage_db
    cur.execute("INSERT dbo.Appointments VALUES (5021, 1001, 1, 0, '2026-03-01T09:00', 1)")
    cur.execute("INSERT ehr.ehr_s09_documents_index VALUES ('T1001', 'D10', '03/02/2026 09:00', NULL), "
                "('T9999', 'D13', '03/01/2026', NULL), ('T1001', 'D14', '31/31/2026', NULL), ('T1001', 'D15', '', NULL)")
    cur.execute("INSERT ehr.ehr_s01_problems VALUES ('T1001', '7010', 'D10'), ('T1001', '7011', ''), "
                "('T1001', '7012', 'D99'), ('T9999', '7013', 'D13')")     # no note id; a note not in S09
    cur.execute("INSERT ehr.ehr_s06_social_history_a VALUES ('T1001', '8001', '03/01/2026')")
    count_sql = ("SELECT (SELECT COUNT(*) FROM ehr.ehr_s01_problems), (SELECT COUNT(*) FROM ehr.ehr_s06_social_history_a), "
                 "(SELECT COUNT(*) FROM ehr.ehr_s09_documents_index)")
    cur.execute(count_sql)
    before = tuple(cur.fetchone())
    counts = run_link(cur, name)
    counts_again = run_link(cur, name)                          # a re-run rebuilds the same rows
    cur.execute(count_sql)
    assert tuple(cur.fetchone()) == before == (4, 1, 4)         # S01-S09 rows unchanged: nothing is dropped
    assert links(cur) == [(5021, "S06", "8001", "same_day")]
    assert counts["S01"] == (4, 0, 0, 0, 2, 2, 0, 0, 0) and counts == counts_again
    assert counts["S09"] == (4, 0, 0, 0, 2, 0, 1, 1, 0)
    assert counts["S02"] == (0, 0, 0, 0, 0, 0, 0, 0, 0)        # a segment not staged yet is reported as zero rows
