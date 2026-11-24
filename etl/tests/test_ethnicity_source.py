"""Demographicsmatch 'Ethnicity 1' is read from the PM table PatientEthnicity (where athenaPractice stores it, like
PatientRace for race); PatientProfile.EthnicityMId is only the fallback. No data, no AWS.
python -m pytest etl/tests/test_ethnicity_source.py -q"""
from __future__ import annotations

import re
from pathlib import Path

ETL = Path(__file__).resolve().parent.parent
PM_E01 = ETL.parent / "sql" / "oregon_migration_queries" / "1_pm_extract" / "PM_E01_demographicsmatch.sql"


def sql(name: str) -> str:
    return (ETL / "sql" / name).read_text(encoding="utf-8")


def test_src_layer_exposes_patient_ethnicity_in_entry_order():
    view = re.search(r"CREATE OR ALTER VIEW src\.patient_ethnicity AS(.*?)\nGO", sql("10_src_views.sql"), re.S).group(1)
    assert "$(SRC_DB).dbo.PatientEthnicity pe JOIN $(SRC_DB).dbo.MedLists m ON m.MedListsId = pe.PatientEthnicityMid" in view
    assert "ROW_NUMBER() OVER (PARTITION BY pe.PatientProfileId ORDER BY pe.PatientEthnicityId) AS seq" in view


def test_xform_takes_the_first_patient_ethnicity_then_the_profile_value_then_the_default():
    xform = sql("30_xform_patient.sql")
    assert "INTO #eth FROM src.patient_ethnicity WHERE seq = 1;" in xform
    assert "LEFT JOIN #eth et     ON et.patient_profile_id = p.patient_profile_id" in xform
    assert "COALESCE(et.e1, p.ethnicity_desc) AS ethnicity_1_src," in xform
    assert ("COALESCE(xe.athena_value, NULLIF(LTRIM(RTRIM(COALESCE(et.e1, p.ethnicity_desc))), ''), 'Patient Declined')"
            " AS ethnicity_1,") in xform
    assert "xe.pm_value  = LTRIM(RTRIM(COALESCE(et.e1, p.ethnicity_desc)))" in xform


def test_first_version_pm_query_reads_patient_ethnicity_too():
    text = PM_E01.read_text(encoding="utf-8")
    assert "FROM dbo.PatientEthnicity pe JOIN dbo.MedLists m ON m.MedListsId = pe.PatientEthnicityMid" in text
    assert "COALESCE(NULLIF(LTRIM(RTRIM(COALESCE(et.e1, em.Description))), ''), 'Patient Declined')" in text
