"""ONA lead 12/11 (via Sam), demographics:
- phones, rule A: athena Mobile = the PM HOME number (else the PM cell, else another non-work number); athena Home = the PM
  cell, else another non-work number (untyped / message / a second home number); Work stays Work;
- patient notes come from PM PatientProfile.AlertNotes (the 'Patient Alert Notes' box), not ProfileNotes.
No data, no AWS.   python -m pytest etl/tests/test_phone_and_notes_rules.py -q"""
from __future__ import annotations

import re
from pathlib import Path

ETL = Path(__file__).resolve().parent.parent
ROOT = ETL.parent
PM_E01 = ROOT / "sql" / "oregon_migration_queries" / "1_pm_extract" / "PM_E01_demographicsmatch.sql"


def xform_patient() -> str:
    return (ETL / "sql" / "30_xform_patient.sql").read_text(encoding="utf-8")


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_mobile_is_the_pm_home_number_first():
    assert "COALESCE(ph.home, ph.mobile, ph.other) AS mobile_phone," in flat(xform_patient())


def test_home_is_the_cell_else_another_non_work_number():
    assert ("CASE WHEN ph.home IS NOT NULL THEN COALESCE(ph.mobile, ph.other) "
            "WHEN ph.mobile IS NOT NULL THEN ph.other END AS home_phone,") in flat(xform_patient())


def test_work_stays_work():
    assert "ph.work AS work_phone" in flat(xform_patient())


def test_other_number_is_untyped_or_a_second_home_never_work_or_fax():
    text = flat(xform_patient())
    assert "CASE WHEN y.v IS NOT NULL AND (y.k IS NULL OR (y.k = 'home' AND y.rk > 1)) THEN 1 ELSE 0 END AS oth" in text
    assert "ROW_NUMBER() OVER (PARTITION BY c.k ORDER BY CASE WHEN c.v IS NULL THEN 1 ELSE 0 END, x.n) AS rk" in text


def test_pm_extract_query_applies_the_same_phone_rule():
    text = flat(PM_E01.read_text(encoding="utf-8"))
    assert "COALESCE(ph.home, ph.mobile, ph.other) AS [Mobile Phone]" in text
    assert ("CASE WHEN ph.home IS NOT NULL THEN COALESCE(ph.mobile, ph.other) "
            "WHEN ph.mobile IS NOT NULL THEN ph.other END AS [Home Phone]") in text


def test_patient_notes_come_from_alert_notes():
    src = (ETL / "sql" / "10_src_views.sql").read_text(encoding="utf-8")
    assert "CAST(pp.AlertNotes AS nvarchar(max)) AS notes" in src
    assert "ProfileNotes" not in src
    assert "CAST(pp.AlertNotes AS varchar(max))" in PM_E01.read_text(encoding="utf-8")


def test_home_contact_preference_follows_the_home_number_to_mobile():
    text = flat(xform_patient())
    assert "WHEN p.contact_by_desc LIKE '%Home%' OR p.contact_by_desc = 'Phone' THEN 'Mobile Phone'" in text


def test_cell_contact_preference_follows_the_cell_number():
    text = flat(xform_patient())
    assert ("WHEN p.contact_by_desc LIKE '%Cell%' OR p.contact_by_desc LIKE '%Mobile%' "
            "THEN CASE WHEN ph.home IS NOT NULL AND ph.mobile IS NOT NULL THEN 'Home Phone' ELSE 'Mobile Phone' END") in text


def test_pm_extract_query_contact_preference_follows_the_numbers():
    text = flat(PM_E01.read_text(encoding="utf-8"))
    assert "WHEN cb.Description LIKE '%Home%' OR cb.Description = 'Phone' THEN 'Mobile Phone'" in text
    assert ("WHEN cb.Description LIKE '%Cell%' OR cb.Description LIKE '%Mobile%' "
            "THEN CASE WHEN ph.home IS NOT NULL AND ph.mobile IS NOT NULL THEN 'Home Phone' ELSE 'Mobile Phone' END") in text


def test_pm_extract_query_takes_patients_registered_on_or_before_the_cutoff():
    text = flat(PM_E01.read_text(encoding="utf-8"))
    assert "DECLARE @CutoffDate date = '2026-11-30';" in text
    assert "AND pp.Created < DATEADD(day, 1, @CutoffDate)" in text


def test_future_appointment_query_uses_the_same_phone_rule_as_demographics():
    e03 = flat((PM_E01.parent / "PM_E03_appointments_future.sql").read_text(encoding="utf-8"))
    assert "COALESCE(ph.home, ph.mobile, ph.other) AS [Mobile Phone]" in e03
    assert ("CASE WHEN ph.home IS NOT NULL THEN COALESCE(ph.mobile, ph.other) "
            "WHEN ph.mobile IS NOT NULL THEN ph.other END AS [Home Phone]") in e03


def test_insurance_query_uses_the_same_phone_rule_as_demographics():
    e02 = flat((PM_E01.parent / "PM_E02_patientinsurance.sql").read_text(encoding="utf-8"))
    assert "COALESCE(ph.home, ph.mobile, ph.other) AS [Mobile Phone]" in e02


def test_insurance_and_appointment_queries_take_the_same_patients_as_demographics():
    for name in ("PM_E02_patientinsurance.sql", "PM_E03_appointments_future.sql"):
        text = flat((PM_E01.parent / name).read_text(encoding="utf-8"))
        assert "DECLARE @CutoffDate date = '2026-11-30';" in text, name
        assert "AND pp.Created < DATEADD(day, 1, @CutoffDate)" in text, name
    e02 = flat((PM_E01.parent / "PM_E02_patientinsurance.sql").read_text(encoding="utf-8"))
    assert "AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL" in e02
    assert "AND pp.Birthdate IS NOT NULL" in e02
