"""Unit tests for etl/ehr_mrn.py (EHR MRN crosswalk file -> validated rows -> SQL load script). Synthetic data only.
   python -m pytest etl/tests/test_ehr_mrn.py -q"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ETL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ETL))
import ehr_mrn  # noqa: E402

HEADER = '"PM_PATIENT_ID","EHR_MRN","EHR_STATUS","PM_ID_ON_2PLUS_EHR_PATIENTS"\n'


def write(tmp_path: Path, text: str, bom: bool = False) -> Path:
    p = tmp_path / "x.csv"
    p.write_bytes(("﻿" if bom else "").encode("utf-8") + text.encode("utf-8"))
    return p


def test_parses_sql_developer_export_with_bom_and_quoted_upper_headers(tmp_path):
    p = write(tmp_path, HEADER + '"1000001","100-AB12001","A","N"\n"1000002","200-AB12001","i","N"\n', bom=True)
    rows, stats = ehr_mrn.parse(p)
    assert rows == [("1000001", "100-AB12001", "A"), ("1000002", "200-AB12001", "I")]
    assert stats == {"rows": 2, "skipped_blank": 0, "skipped_bad": 0, "pm_ids": 2, "pm_ids_on_2plus": 0}


def test_status_column_is_optional(tmp_path):
    p = write(tmp_path, "pm_patient_id,ehr_mrn\n1000001,100-AB12001\n")
    rows, _ = ehr_mrn.parse(p)
    assert rows == [("1000001", "100-AB12001", None)]


def test_missing_required_column_fails(tmp_path):
    p = write(tmp_path, "pm_patient_id,mrn\n1000001,100-AB12001\n")
    with pytest.raises(ehr_mrn.CrosswalkFileError, match="ehr_mrn"):
        ehr_mrn.parse(p)


def test_blank_and_bad_rows_are_counted_not_loaded(tmp_path):
    long_id = "9" * 21
    p = write(tmp_path, HEADER + '"","100-AB12001","A","N"\n"1000001","","A","N"\n'
                       f'"{long_id}","100-AB12001","A","N"\n"1000002","200-AB12001","A","N"\n'
                       '"5 rows selected."\n')
    rows, stats = ehr_mrn.parse(p)
    assert rows == [("1000002", "200-AB12001", "A")]
    assert stats["skipped_blank"] == 2 and stats["skipped_bad"] == 2


def test_values_are_trimmed_and_duplicate_pm_ids_counted(tmp_path):
    p = write(tmp_path, HEADER + '" 1000001 "," 100-AB12001 ","A","Y"\n"1000001","300-AB12001","O","Y"\n')
    rows, stats = ehr_mrn.parse(p)
    assert rows[0] == ("1000001", "100-AB12001", "A")
    assert stats["pm_ids"] == 1 and stats["pm_ids_on_2plus"] == 1


def test_empty_file_fails(tmp_path):
    with pytest.raises(ehr_mrn.CrosswalkFileError):
        ehr_mrn.parse(write(tmp_path, ""))


def test_to_sql_truncates_escapes_and_batches():
    rows = [(str(1000000 + i), f"{i}-AB12001", "A") for i in range(2500)] + [("1", "O'X", None)]
    sql = ehr_mrn.to_sql(rows)
    assert sql.startswith("SET NOCOUNT ON;\nTRUNCATE TABLE ref.ehr_mrn;")
    assert sql.count("INSERT ref.ehr_mrn") == 3                      # 1000 + 1000 + 501
    assert "('1', 'O''X', NULL)" in sql


def test_to_sql_with_no_rows_only_truncates():
    assert "INSERT" not in ehr_mrn.to_sql([])


def test_cli_writes_sql_and_prints_counts_only(tmp_path):
    src = write(tmp_path, HEADER + '"1000001","100-AB12001","A","N"\n')
    dst = tmp_path / "load.sql"
    r = subprocess.run([sys.executable, str(ETL / "ehr_mrn.py"), str(src), str(dst)], capture_output=True, text=True)
    assert r.returncode == 0
    assert r.stdout.strip().startswith("ROWS=1 ")
    assert "100-AB12001" not in r.stdout and "1000001" not in r.stdout   # never prints identifiers
    assert "('1000001', '100-AB12001', 'A')" in dst.read_text(encoding="utf-8")


def test_cli_fails_loudly_on_bad_file(tmp_path):
    src = write(tmp_path, "a,b\n1,2\n")
    r = subprocess.run([sys.executable, str(ETL / "ehr_mrn.py"), str(src), str(tmp_path / "o.sql")],
                       capture_output=True, text=True)
    assert r.returncode != 0 and "EHR MRN FILE FAILED" in r.stderr
