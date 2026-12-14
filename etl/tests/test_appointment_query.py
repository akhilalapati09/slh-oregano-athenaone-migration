"""The client-approved appointment query (PM_E03), its result summary (PM_A4) and the ETL build the same file.
Text checks only - no database.   python -m pytest etl/tests/test_appointment_query.py -q"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "sql" / "oregon_migration_queries"


def code(path: Path) -> str:
    return re.sub(r"--[^\n]*", "", re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S))


E03 = PACK / "1_pm_extract" / "PM_E03_appointments_future.sql"
A4 = PACK / "2_pm_audit" / "PM_A4_appointment_results.sql"


def test_headers_are_exactly_the_athena_appointment_headers():
    views = (ROOT / "etl/sql/50_out_views.sql").read_text(encoding="utf-8")
    view = re.search(r"VIEW out\.appointment_future AS(.*?)\nGO", views, re.S)
    assert re.findall(r"AS \[([^\]]+)\]", code(E03)) == re.findall(r"AS \[([^\]]+)\]", view.group(1))


def test_both_queries_leave_out_what_the_etl_leaves_out():
    for f in (E03, A4):
        c = code(f)
        assert "ApptKind" in c and "ISNULL(a.Canceled, 0)" in c and "a.ApptStart >= @FromDate" in c, f.name
        assert "'Obsolete%'" in c and "ISNULL(pp.pstatus, 'A')" in c and "pp.Birthdate IS" in c, f.name
    assert "n.last_name IS NOT NULL AND n.first_name IS NOT NULL AND pp.Birthdate IS NOT NULL" in code(E03)


def test_state_and_zip_follow_the_shared_rules():
    c = code(E03)
    assert "CASE WHEN LEN(LTRIM(RTRIM(pp.State))) = 2 THEN UPPER(LTRIM(RTRIM(pp.State))) END AS [State or Province]" in c
    assert "REPLACE(pp.Zip, '-', '')" in c


def test_results_query_is_counts_only():
    c = code(A4)
    selected = " ".join(re.findall(r"\nSELECT (?!a\.)(.*?)\n?\s+FROM #appt", c, re.S))
    assert "COUNT(" in selected and not re.search(r"pp\.|AppointmentsId|Notes|SSN|PatientId", selected)
    assert len(re.findall(r"\nSELECT (?!a\.)", c)) == 6
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|EXEC)\b", c) and "INTO #appt" in c


RESOURCE_RULE = "CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END"


def test_a_pm_resource_is_the_calendar_when_the_appointment_has_one():
    """ONA lead 12/11: VFT OCT / infusion chairs / EEG / Injections (DoctorFacility.Type 6) were sent to the doctor's
    calendar because COALESCE(DoctorId, ResourceId) lets the doctor win. A Type 6 resource now wins."""
    files = (E03, A4, ROOT / "etl" / "sql" / "10_src_views.sql")
    for f in files:
        c = re.sub(r"\s+", " ", code(f))
        assert RESOURCE_RULE in c, f.name
        assert "DoctorFacility res ON res.DoctorFacilityId = a.ResourceId" in c, f.name
        assert c.count("COALESCE(a.DoctorId, a.ResourceId)") == c.count(RESOURCE_RULE), f.name
