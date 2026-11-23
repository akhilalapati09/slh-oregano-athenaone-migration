"""Unit tests for the athena load-file validator and the provider file builder (synthetic data only).
    python -m pytest etl/tests/test_validate_load.py -q"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from validate import providers, rules  # noqa: E402
from validate.spec import Column, Spec  # noqa: E402
import validate_load as vl  # noqa: E402

DEMO = Spec("Demographicsmatch", ["Last Name", "First Name", "DOB", "Legal Sex", "Home Phone", "State or Province", "Zip Code",
                                  "Record Number Category 1", "Client Record Number 1"],
            {"Last Name": Column("Required", 60), "First Name": Column("Required", 35), "DOB": Column("Required", 10),
             "Legal Sex": Column("Recommended", None), "Home Phone": Column("Recommended", 20),
             "State or Province": Column("Recommended", 10), "Zip Code": Column("Recommended", 10),
             "Record Number Category 1": Column("Recommended", 50), "Client Record Number 1": Column("Recommended", 50)})


# ---------- pure rules
@pytest.mark.parametrize("npi,ok", [("1234567893", True), ("1234567890", False), ("123456789", False), ("12345678AB", False)])
def test_npi_check_digit(npi, ok):
    assert rules.npi_valid(npi) is ok


@pytest.mark.parametrize("col,value,issue", [
    ("DOB", "1970-01-15", "BAD_DATE"), ("DOB", "01/15/1970", None), ("DOB", "02/30/1970", "BAD_DATE"),
    ("Legal Sex", "X", "BAD_SEX"), ("Legal Sex", "F", None),
    ("Home Phone", "54155512", "BAD_PHONE"), ("Home Phone", "(541) 555-1212", None),
    ("State or Province", "Oregon", "BAD_STATE"), ("Zip Code", "9740", "BAD_ZIP"), ("Zip Code", "97401-1234", None),
    ("Start Time", "25:00", "BAD_TIME"), ("Start Time", "09:30 AM", None), ("Duration", "15.5", "BAD_INTEGER"),
    ("Client Record Number 1", "NULL", "LITERAL_NULL")])
def test_format_rules(col, value, issue):
    assert rules.format_issue(col, value) == issue


def test_literal_null_in_a_name_is_only_a_warning_code():
    assert rules.format_issue("Last Name", "NULL") == "NULL_TEXT_IN_NAME"


def test_lookup_columns_skip_length_and_flag_unmapped_pm_values():
    spec = Spec("Appointment", ["Department", "Patient Status"],
                {"Department": Column("Required", 12), "Patient Status": Column(None, 1)})
    lookups = {"Department": {"Main Clinic"}}
    assert rules.row_issues({"Department": "Main Clinic", "Patient Status": "active"}, spec, lookups) == []
    assert rules.row_issues({"Department": "Oregon Neurology Associates", "Patient Status": "active"}, spec, lookups) == [
        ("Department", "UNMAPPED_PM_VALUE")]
    assert vl.is_reject(spec, "Department", "UNMAPPED_PM_VALUE") is True                 # Required lookup -> row rejected
    demo = Spec("Demographicsmatch", ["Primary Department"], {"Primary Department": Column("Recommended", 12)})
    assert vl.is_reject(demo, "Primary Department", "UNMAPPED_PM_VALUE") is False        # value dropped, row loads


def test_header_check_exact_order_and_allowed_extras():
    extra = ["Record Number Category 2", "Client Record Number 2"]
    assert rules.header_issues(DEMO.headers + extra, DEMO) == []
    assert rules.header_issues(list(reversed(DEMO.headers)), DEMO)[0].startswith("ORDER")
    assert rules.header_issues(DEMO.headers + ["Favourite Colour"], DEMO) == ["UNEXPECTED: Favourite Colour"]
    assert rules.header_issues(DEMO.headers[:-1], DEMO) == ["MISSING: Client Record Number 1"]


def test_row_issues_required_blank_and_too_long():
    row = {"Last Name": "", "First Name": "X" * 36, "DOB": "01/15/1970", "Legal Sex": "F", "Home Phone": "",
           "State or Province": "OR", "Zip Code": "97401", "Record Number Category 1": "Legacy Patient ID",
           "Client Record Number 1": "100001"}
    assert sorted(rules.row_issues(row, DEMO)) == [("First Name", "TOO_LONG"), ("Last Name", "REQUIRED_BLANK")]


# ---------- provider files
def _worksheet(tmp_path: Path) -> Path:
    p = tmp_path / "provider_worksheet.csv"
    cols = ["PM Provider ID", "PM Provider Type", "Active", "PM Name (crosswalk key)", "Last Name", "First Name", "Middle Name",
            "Suffix", "NPI", "Specialty", "Patients (usual provider)", "Appointments (all)", "Future Appointments", "Encounters",
            "Last Seen", "athena Provider"]
    rows = [["1", "Doctor", "Y", "TESTDOC, ALPHA", "TESTDOC", "ALPHA", "", "MD", "1234567893", "Neurology", "10", "50", "5", "40",
             "11/20/2026", ""],
            ["2", "Resource", "Y", "PT ROOM", "", "", "", "", "", "", "0", "9", "2", "0", "11/21/2026", ""],
            ["3", "Referring doctor", "Y", "TESTREF, BETA", "TESTREF", "BETA", "", "", "1234567890", "Family", "0", "0", "0", "3",
             "", ""],
            ["4", "Doctor", "N", "TESTDOC, GAMMA", "TESTDOC", "GAMMA", "", "", "", "", "0", "4", "1", "0", "11/30/2026", ""]]
    with p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh); w.writerow(cols); w.writerows(rows)
    return p


def test_provider_files_split_and_flags(tmp_path):
    counts = providers.build(_worksheet(tmp_path), tmp_path)
    assert counts == {"provider": 3, "referring_provider": 1}
    with open(tmp_path / "provider_load_DRAFT.csv", newline="", encoding="utf-8") as fh:
        prov = list(csv.DictReader(fh))
    assert [r["PM Provider Type"] for r in prov] == ["Doctor", "Doctor", "Resource"]        # future appointments first
    flags = {r["PM Name"]: r["Validation"] for r in prov}
    assert flags["TESTDOC, ALPHA"] == "OK"
    assert "NPI_MISSING" in flags["TESTDOC, GAMMA"] and "INACTIVE_WITH_FUTURE_APPOINTMENTS" in flags["TESTDOC, GAMMA"]
    assert flags["PT ROOM"] == "RESOURCE - client to choose athena schedule"
    with open(tmp_path / "referringprovider_load_DRAFT.csv", newline="", encoding="utf-8") as fh:
        ref = list(csv.DictReader(fh))
    assert ref[0]["Validation"] == "NPI_CHECK_DIGIT"


# ---------- end to end on a tiny synthetic run folder
def _write(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh); w.writerow(header); w.writerows(rows)


def test_cross_file_orphans_and_report_has_no_values(tmp_path, monkeypatch):
    monkeypatch.setattr(vl, "load_specs", lambda: {"Demographicsmatch": DEMO})
    _write(tmp_path / "demographicsmatch.csv", DEMO.headers,
           [["TESTPATIENT", "SAMPLE", "01/15/1970", "F", "", "OR", "97401", "Legacy Patient ID", "100001"]])
    _write(tmp_path / "patientinsurance.csv", ["Record Number Category 1", "Client Record Number 1"],
           [["Legacy Patient ID", "100001"], ["Legacy Patient ID", "999999"]])
    _write(tmp_path / "provider_worksheet.csv", ["PM Provider ID", "PM Provider Type", "Active", "PM Name (crosswalk key)",
                                                 "Last Name", "First Name", "Middle Name", "Suffix", "NPI", "Specialty",
                                                 "Patients (usual provider)", "Appointments (all)", "Future Appointments",
                                                 "Encounters", "Last Seen", "athena Provider"], [])
    report = vl.validate(tmp_path)
    assert report.cross["patientinsurance: patients not in demographicsmatch"] == 1
    text = report.render()
    assert "TESTPATIENT" not in text and "999999" not in text and "100001" not in text

    from openpyxl import load_workbook
    from validate import report_xlsx
    out = report_xlsx.write(report, tmp_path, {"Demographicsmatch": DEMO}, tmp_path / "report.xlsx")
    wb = load_workbook(out)
    assert wb.sheetnames[:3] == ["Summary", "Issues", "Cross-file checks"] and "Client actions" in wb.sheetnames
    cells = " ".join(str(c.value) for s in ("Summary", "Issues", "Cross-file checks") for r in wb[s].iter_rows() for c in r)
    assert "TESTPATIENT" not in cells and "999999" not in cells and "100001" not in cells
    assert wb["Summary"]["D2"].value == "=B2-C2"                                        # loads = rows - rejects, live
