"""Demographicsmatch 'Usual Provider' comes from the PM Resp Provider (PatientProfile.DoctorId), never from Primary Care
(PatientProfile.PrimaryCareDoctorId). No data, no AWS.   python -m pytest etl/tests/test_usual_provider_source.py -q"""
from __future__ import annotations

import csv
import re
from pathlib import Path

ETL = Path(__file__).resolve().parent.parent
ROOT = ETL.parent
PM_E01 = ROOT / "sql" / "oregon_migration_queries" / "1_pm_extract" / "PM_E01_demographicsmatch.sql"


def patient_view() -> str:
    text = (ETL / "sql" / "10_src_views.sql").read_text(encoding="utf-8")
    return re.search(r"CREATE OR ALTER VIEW src\.patient AS(.*?)\nGO", text, re.S).group(1)


def test_src_patient_usual_provider_is_the_resp_provider():
    view = patient_view()
    assert "pp.DoctorId AS usual_provider_id" in view
    assert "DoctorFacility doc ON doc.DoctorFacilityId = pp.DoctorId;" in view
    assert "PrimaryCareDoctorId" not in view


def test_pm_extract_query_joins_usual_provider_on_the_resp_provider():
    text = PM_E01.read_text(encoding="utf-8")
    assert "LEFT JOIN dbo.DoctorFacility doc ON doc.DoctorFacilityId = pp.DoctorId\n" in text
    assert "PrimaryCareDoctorId" not in text


def test_column_map_documents_the_resp_provider_source():
    rows = list(csv.DictReader((ETL / "meta" / "column_map.csv").open(encoding="utf-8-sig")))
    fields = [next(v for k, v in r.items() if "DoctorId" in (v or "")) for r in rows
              if r["athena_column"] in ("Usual Provider", "Patients (usual provider)")]
    assert len(fields) == 2
    assert all(f.startswith("DoctorId (Resp Provider)") for f in fields), fields
