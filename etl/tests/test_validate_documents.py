"""athena Documents import: spec headers, category list and the validation rules for the Documents files built from EHR_S11
(oregon_sync/controller/athena_documents.py). Synthetic rows only.
    python -m pytest etl/tests/test_validate_documents.py -q"""
from __future__ import annotations

import csv
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import validate_load as vl
from validate import rules
from validate.spec import load_cache

REPO = Path(__file__).resolve().parents[2]
HEADERS = ["Last Name", "First Name", "Patient ID", "Middle Name", "Legal Sex", "DOB", "SSN", "Address", "Address Line 2",
           "City", "State", "ZIP Code", "Home Phone", "Work Phone", "Mobile Phone", "Department", "Document Date/Time",
           "Document Category", "Document Label", "Document Link", "Identity Name", "Internal Notes/Description", "Notes",
           "Deleted Y/N", "Record Number Category 1", "Client Record Number 1"]
NOW = datetime(2026, 12, 2, 12, 0)
LINK = "s3://slh-rpa-intg/migration/Oregon/sync/documents/ab/" + "ab" * 32 + ".pdf"


def _row(**overrides) -> dict[str, str]:
    row = dict.fromkeys(HEADERS, "")
    row.update({"Last Name": "TESTPATIENT", "First Name": "TEST", "DOB": "01/15/1970", "Legal Sex": "F",
                "Document Date/Time": "03/04/2020 10:30", "Document Category": "Lab Result", "Document Link": LINK,
                "Identity Name": "TEST-IDENTITY", "Deleted Y/N": "N", "Record Number Category 1": "Legacy Patient ID",
                "Client Record Number 1": "TP-1001"})
    row.update(overrides)
    return row


def _issues(row: dict[str, str]) -> set[tuple[str, str]]:
    spec = load_cache()["Document"]
    return set(rules.row_issues(row, spec)) | set(rules.document_issues(row, vl.document_categories(), NOW))


def test_document_headers_match_spec_order():
    assert load_cache()["Document"].headers == HEADERS


def test_category_list_is_the_spec_sheet():
    cats = vl.document_categories()
    assert len(cats) == 34 and "Admin - Signed Forms & Letters" in cats and "Lab Result" in cats


def test_every_s11_category_is_an_athena_category():
    sql = (REPO / "sql" / "oregon_migration_queries" / "3_ehr_extract" / "EHR_S11_attached_files.sql").read_text(encoding="utf-8")
    sql = sql.split("dmap AS (", 1)[1].split("FROM ML.DOCTYPES dt)", 1)[0]
    mapped = {m.replace("' || CHR(38) || '", "&") for m in re.findall(r"THEN '((?:[^']|' \|\| CHR\(38\) \|\| ')+)'", sql)}
    mapped -= {"APPEND", "DROP", "SKIP", "UNMAPPED"}
    assert mapped and mapped <= vl.document_categories()


def test_valid_row_has_no_issue():
    assert _issues(_row()) == set()


@pytest.mark.parametrize("col", ["Document Date/Time", "Document Category", "Document Link"])
def test_required_columns(col):
    assert (col, "REQUIRED_BLANK") in _issues(_row(**{col: ""}))


@pytest.mark.parametrize("value", ["03/04/2020", "2020-03-04 10:30", "03/04/2020 10:30 AM", "13/04/2020 10:30",
                                   "03/04/2020 24:00"])
def test_date_time_format(value):
    assert ("Document Date/Time", "BAD_DATETIME") in _issues(_row(**{"Document Date/Time": value}))


def test_date_time_in_the_future():
    assert ("Document Date/Time", "FUTURE_DATE") in _issues(_row(**{"Document Date/Time": "12/02/2026 12:01"}))
    assert _issues(_row(**{"Document Date/Time": "12/02/2026 12:00"})) == set()


def test_category_must_be_in_the_list():
    assert ("Document Category", "BAD_CATEGORY") in _issues(_row(**{"Document Category": "Clinical Notes"}))


@pytest.mark.parametrize("link", ["https://x/a.pdf", "s3://Bucket/a.pdf", "s3://bucket/a.docx", "s3://bucket/", "a.pdf"])
def test_link_must_be_an_s3_link_to_an_accepted_format(link):
    assert ("Document Link", "BAD_LINK") in _issues(_row(**{"Document Link": link}))


def test_link_case_insensitive_extension():
    assert _issues(_row(**{"Document Link": LINK[:-4] + ".TIFF"})) == set()


@pytest.mark.parametrize("category", ["Encounter Document - Progress Note", "Medical Record Document - Flowsheet",
                                      "Prescription - Prior Authorization Request", "Cover Sheet"])
def test_label_blank_for_categories_without_labels(category):
    assert ("Document Label", "LABEL_NOT_ALLOWED") in _issues(_row(**{"Document Category": category,
                                                                      "Document Label": "X"}))
    assert ("Document Label", "LABEL_NOT_ALLOWED") not in _issues(_row(**{"Document Label": "X"}))


def test_max_lengths_from_the_spec():
    assert ("Internal Notes/Description", "TOO_LONG") in _issues(_row(**{"Internal Notes/Description": "x" * 4001}))
    assert ("Identity Name", "TOO_LONG") in _issues(_row(**{"Identity Name": "x" * 51}))


def _write(folder: Path, rows: list[dict[str, str]], name: str = "Documents_0001.csv") -> Path:
    (folder / "documents").mkdir(parents=True, exist_ok=True)
    path = folder / "documents" / name
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, HEADERS)
        w.writeheader()
        w.writerows(rows)
    return path


def test_folder_with_documents_only_is_validated(tmp_path, monkeypatch):
    monkeypatch.setattr(vl, "XW_DIR", tmp_path / "xw")
    _write(tmp_path, [_row(), _row(**{"Document Date/Time": "12/31/2099 10:00"}), _row(**{"Document Link": "x.pdf"})])
    rep = vl.validate(tmp_path, now=NOW)
    res = rep.files["documents/Documents_0001.csv"]
    assert res.rows == 3 and res.rows_rejected == 2 and res.headers == []
    assert rep.missing_files == [] and rep.rejections == 2


def test_department_crosswalk_empty_warns_once(tmp_path, monkeypatch):
    (tmp_path / "xw").mkdir()
    (tmp_path / "xw" / "department.csv").write_text("pm_value,athena_value,notes\n", encoding="utf-8")
    monkeypatch.setattr(vl, "XW_DIR", tmp_path / "xw")
    _write(tmp_path, [_row(Department="ONA CLINIC"), _row(Department="OTHER")])
    rep = vl.validate(tmp_path, now=NOW)
    res = rep.files["documents/Documents_0001.csv"]
    assert res.warnings == ["DEPARTMENT_CROSSWALK_EMPTY"] and not res.issues and res.rows_rejected == 0
    assert "DEPARTMENT_CROSSWALK_EMPTY" in rep.render()


def test_department_checked_once_the_crosswalk_has_rows(tmp_path, monkeypatch):
    (tmp_path / "xw").mkdir()
    (tmp_path / "xw" / "department.csv").write_text("pm_value,athena_value,notes\nONA,ONA CLINIC,\n", encoding="utf-8")
    monkeypatch.setattr(vl, "XW_DIR", tmp_path / "xw")
    _write(tmp_path, [_row(Department="ONA CLINIC"), _row(Department="OTHER")])
    res = vl.validate(tmp_path, now=NOW).files["documents/Documents_0001.csv"]
    assert res.warnings == [] and res.issues == {("Department", "UNMAPPED_PM_VALUE"): 1}


def test_main_accepts_a_documents_only_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(vl, "XW_DIR", tmp_path / "xw")
    _write(tmp_path, [_row()])
    assert vl.main([str(tmp_path)]) == 0
