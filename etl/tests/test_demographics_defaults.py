"""Demographicsmatch defaults when PM has no value: Race / Ethnicity 1 / Primary Language -> 'Patient Declined' (athena
valid value on the spec's Race / Ethnicity / Primary Language sheets), Marital Status -> 'U' (athena ID for UNKNOWN; the
column is 1 character). No data, no AWS.   python -m pytest etl/tests/test_demographics_defaults.py -q"""
from __future__ import annotations

import sys
from pathlib import Path

ETL = Path(__file__).resolve().parent.parent
ROOT = ETL.parent
PM_E01 = ROOT / "sql" / "oregon_migration_queries" / "1_pm_extract" / "PM_E01_demographicsmatch.sql"
sys.path.insert(0, str(ETL))


def sql(name: str) -> str:
    return (ETL / "sql" / name).read_text(encoding="utf-8")


def column_expr(text: str, alias: str) -> str:
    """The SELECT-list text that ends in 'AS <alias>,' (from the previous ' AS x,' / line start)."""
    end = text.index(f" AS {alias},")
    return text[text.rindex(",\n", 0, end) + 1:end]


def test_race_ethnicity_language_default_to_patient_declined_when_pm_is_blank():
    xform = sql("30_xform_patient.sql")
    for alias in ("race", "ethnicity_1", "primary_language"):
        expr = column_expr(xform, alias).split(f"{alias}_src,")[-1]
        assert expr.rstrip().endswith("'Patient Declined')"), (alias, expr)


def test_race2_and_race3_stay_blank_when_pm_is_blank():
    xform = sql("30_xform_patient.sql")
    assert "COALESCE(xr2.athena_value, rc.r2) AS race2," in xform
    assert "COALESCE(xr3.athena_value, rc.r3) AS race3," in xform


def test_marital_status_defaults_to_unknown_code():
    assert "WHEN p.marital_desc LIKE 'Unk%' THEN 'U' ELSE 'U' END AS marital_status," in sql("30_xform_patient.sql")


def test_unrecognised_marital_text_is_still_reported_as_an_issue():
    assert ("('marital_status', 'R-MARITAL', p.marital_status_src,\n"
            "                      CASE WHEN p.marital_status <> 'U' OR p.marital_status_src LIKE 'Unk%' "
            "THEN p.marital_status END),") in sql("35_issues.sql")


def test_first_version_pm_query_applies_the_same_defaults():
    text = PM_E01.read_text(encoding="utf-8")
    assert text.count("'Patient Declined')") == 3
    assert "WHEN ms.Description LIKE 'Unk%'      THEN 'U' ELSE 'U' END" in text


def test_validator_accepts_the_default_values_without_a_crosswalk_row(tmp_path, monkeypatch):
    import validate_load
    monkeypatch.setattr(validate_load, "XW_DIR", tmp_path)          # no crosswalk files at all
    spec = next(s for s in validate_load.load_specs().values() if s.name == "Demographicsmatch")
    lookups = validate_load.lookups_for(spec)
    for col in ("Race", "Ethnicity 1", "Primary Language"):
        assert "Patient Declined" in lookups[col], col
    assert "Patient Declined" not in lookups["Race2"] and "Patient Declined" not in lookups["Usual Provider"]


def test_patients_without_last_name_first_name_or_dob_are_excluded_with_a_reason():
    xform = sql("30_xform_patient.sql")
    assert "CAST(CASE WHEN inc.reason IS NULL THEN 1 ELSE 0 END AS bit) AS include_flag, inc.reason AS exclude_reason," in xform
    assert ("CROSS APPLY (SELECT CASE WHEN ISNULL(p.status_desc, '') LIKE 'Obsolete%' OR ISNULL(p.pstatus, 'A') = 'O' "
            "THEN 'obsolete chart'\n"
            "                         WHEN xform.fn_text(p.last_name, 60) IS NULL OR xform.fn_text(p.first_name, 35) IS NULL\n"
            "                           OR xform.fn_mdy(p.birthdate) IS NULL THEN 'missing last name, first name or DOB' "
            "END AS reason) inc\n") in xform


def test_first_version_pm_query_leaves_out_patients_without_name_or_dob():
    text = PM_E01.read_text(encoding="utf-8")
    assert "AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL" in text
    assert "AND pp.Birthdate IS NOT NULL" in text
