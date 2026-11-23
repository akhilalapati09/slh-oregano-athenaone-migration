"""Clientrecordnumber layout vs the athena spec (Clientrecordnumber Specifications.xlsx: one category/number pair per row,
so 2 record numbers = 2 rows per patient). No data, no AWS.   python -m pytest etl/tests/test_crn_layout.py -q"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

ETL = Path(__file__).resolve().parent.parent
ROOT = ETL.parent
ATHENA_CRN_HEADER = ["Patient ID", "Last Name", "First Name", "Middle Name", "Legal Sex", "DOB", "SSN", "Address",
                     "Address Line 2", "City", "State", "ZIP Code", "Home Phone", "Work Phone", "Mobile Phone",
                     "Provider Group", "Record Number Category", "Client Record Number"]


def sql(name: str) -> str:
    return (ETL / "sql" / name).read_text(encoding="utf-8")


def crn_view() -> str:
    return re.search(r"CREATE OR ALTER VIEW out\.clientrecordnumber AS(.*?)\nGO", sql("50_out_views.sql"), re.S).group(1)


def test_column_map_matches_athena_spec_header_exactly():
    rows = [r for r in csv.DictReader((ETL / "meta" / "column_map.csv").open(encoding="utf-8-sig"))
            if r["athena_file"] == "Clientrecordnumber"]
    assert [r["athena_column"] for r in sorted(rows, key=lambda r: int(r["order"]))] == ATHENA_CRN_HEADER


def test_output_view_has_spec_header_and_one_row_per_patient_and_category():
    view = crn_view()
    assert re.findall(r"AS \[([^\]]+)\]", view) == ATHENA_CRN_HEADER
    assert "record_number_category" in view and "record_number " in view
    assert "ORDER BY patient_profile_id, record_seq;" in view


def test_xform_emits_two_records_per_patient_keyed_by_seq():
    text = sql("36_xform_crn.sql")
    assert "CROSS JOIN (VALUES (1), (2)) s (record_seq)" in text
    assert "PRIMARY KEY (patient_profile_id, record_seq)" in text
    assert "WHEN 1 THEN '$(RECORD_CATEGORY)' ELSE '$(EHR_RECORD_CATEGORY)'" in text


def test_recon_expects_two_crn_rows_per_patient():
    assert "SELECT 'crn', 2 * (SELECT COUNT(*) FROM xform.patient)" in sql("60_recon.sql")


def test_ehr_dq_checks_only_look_at_the_ehr_row():
    dq = sql("40_dq.sql")
    for check in ("DQ-14", "DQ-15", "DQ-16"):
        block = dq[dq.index(f"'{check}'"):].split("UNION ALL")[0]
        assert "record_seq = 2" in block, check


def test_categories_are_the_athena_custom_fields(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "aws" / "monitor"))
    monkeypatch.syspath_prepend(str(ETL))
    import run_etl
    cfg = run_etl.CLIENTS["oregano"]
    assert (cfg["record_category"], cfg["ehr_record_category"]) == ("Legacy Patient ID", "Legacy EHR ID")


def test_pm_reference_scripts_use_the_same_match_key_category():
    pm = ROOT / "sql" / "oregon_migration_queries" / "1_pm_extract"
    for f in ("PM_E01_demographicsmatch.sql", "PM_E02_patientinsurance.sql", "PM_E03_appointments_future.sql"):
        assert "@RecordCategory varchar(50) = 'Legacy Patient ID'" in (pm / f).read_text(encoding="utf-8"), f


if __name__ == "__main__":
    sys.exit(__import__("pytest").main([__file__, "-q"]))


def test_crn_drop_runs_in_its_own_batch():
    """Run 12 (2026-11-23) failed with Msg 207: one batch compiled against the old 1-row table before DROP ran."""
    sql = (Path(__file__).resolve().parents[1] / "sql" / "36_xform_crn.sql").read_text(encoding="utf-8").splitlines()
    i = next(n for n, line in enumerate(sql) if line.startswith("DROP TABLE IF EXISTS xform.client_record_number"))
    assert sql[i + 1].split("--")[0].strip() == "GO"


def test_demographicsmatch_carries_legacy_ehr_id_as_pair_2():
    """athena allows extra custom field pairs after the template; pair 2 = Legacy EHR ID, same value as CRN row 2."""
    etl = Path(__file__).resolve().parents[1]
    with open(etl / "meta" / "column_map.csv", newline="", encoding="utf-8-sig") as fh:
        demo = [r["athena_column"] for r in csv.DictReader(fh) if r["athena_file"] == "Demographicsmatch"]
    assert demo[-4:] == ["Record Number Category 1", "Client Record Number 1",
                         "Record Number Category 2", "Client Record Number 2"]
    views = (etl / "sql" / "50_out_views.sql").read_text(encoding="utf-8")
    demo_view = views[views.index("CREATE OR ALTER VIEW out.demographicsmatch"):views.index("CREATE OR ALTER VIEW out.patientinsurance")]
    assert "ehr_record_category                      AS [Record Number Category 2]" in demo_view
    assert "ehr_record_number                        AS [Client Record Number 2]" in demo_view
    crn = (etl / "sql" / "36_xform_crn.sql").read_text(encoding="utf-8")
    assert "c.record_seq = 2 AND c.include_flag = 1" in crn
    assert crn.index("ALTER TABLE xform.patient ADD") < crn.index("GO  -- own batch: the UPDATE") < crn.index("UPDATE pt")
