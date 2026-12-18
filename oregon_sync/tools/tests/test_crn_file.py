"""crn_file: the athena Clientrecordnumber file from the PM demographics file + the EHR MRN crosswalk (L2). Synthetic data."""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from oregon_sync.tools import crn_file

DEMO_HEADER = ["Patient ID", "Last Name", "First Name", "Middle Name", "Legal Sex", "DOB", "SSN", "Address",
               "Address Line 2", "City", "State or Province", "Zip Code", "Home Phone", "Work Phone", "Mobile Phone",
               "Provider Group", "Extra", "Record Number Category 1", "Client Record Number 1"]


def _demo(path: Path, *pm_ids: str) -> Path:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(DEMO_HEADER)
        for i, pm in enumerate(pm_ids):
            w.writerow(["", f"Test{i}", "Pat", "", "F", "01/02/1990", "", "1 Main St", "", "Town", "OR", "97401",
                        "", "", "", "ONA", "x", "Legacy Patient ID", pm])
    return path


def _xw(path: Path, rows: list[tuple[str, str, str]], upper: bool = True) -> Path:
    head = ["PM_PATIENT_ID", "EHR_MRN", "EHR_STATUS", "PM_ID_ON_2PLUS_EHR_PATIENTS"]
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(head if upper else [h.lower() for h in head])
        for pm, mrn, st in rows:
            w.writerow([pm, mrn, st, "N"])
    return path


def _read(path: Path) -> list[dict]:
    return list(csv.DictReader(path.open(encoding="utf-8", newline="")))


def _build(tmp_path, demo_ids, xw_rows, upper=True):
    out = tmp_path / "out" / "clientrecordnumber.csv"
    stats = crn_file.build(_demo(tmp_path / "d.csv", *demo_ids), _xw(tmp_path / "x.csv", xw_rows, upper), out,
                           repo=tmp_path / "repo")
    return out, stats


def test_two_rows_per_patient_with_one_chart_in_the_athena_header(tmp_path):
    out, stats = _build(tmp_path, ["100"], [("100", "7000001", "A")])
    rows = _read(out)
    assert list(rows[0]) == crn_file.ATHENA_CRN_HEADER
    assert [(r["Record Number Category"], r["Client Record Number"]) for r in rows] == [
        ("Legacy Patient ID", "100"), ("Legacy EHR ID", "7000001")]
    assert rows[1]["State"] == "OR" and rows[1]["ZIP Code"] == "97401" and rows[1]["DOB"] == "01/02/1990"
    assert stats["patients"] == 1 and stats["ehr_rows"] == 1


def test_patient_without_a_chart_gets_only_the_pm_row(tmp_path):
    out, stats = _build(tmp_path, ["100", "200"], [("100", "7000001", "A")])
    assert [r["Client Record Number"] for r in _read(out)] == ["100", "7000001", "200"]
    assert stats["no_ehr_chart"] == 1


def test_obsolete_chart_is_ignored_when_a_live_chart_exists(tmp_path):
    out, _ = _build(tmp_path, ["100"], [("100", "7000001", "O"), ("100", "7000002", "A")])
    assert _read(out)[1]["Client Record Number"] == "7000002"


def test_only_obsolete_charts_still_link(tmp_path):
    out, _ = _build(tmp_path, ["100"], [("100", "7000001", "O")])
    assert _read(out)[1]["Client Record Number"] == "7000001"


def test_two_live_charts_are_left_out_for_review(tmp_path):
    out, stats = _build(tmp_path, ["100"], [("100", "7000001", "A"), ("100", "7000002", "")])
    assert [r["Record Number Category"] for r in _read(out)] == ["Legacy Patient ID"]
    assert stats["two_plus_charts_review"] == 1


def test_crosswalk_headers_in_any_case_and_padded_ids(tmp_path):
    out, _ = _build(tmp_path, ["100"], [(" 100 ", " 7000001 ", "a")], upper=False)
    assert _read(out)[1]["Client Record Number"] == "7000001"


def test_crlf_and_no_bom(tmp_path):
    out, _ = _build(tmp_path, ["100"], [("100", "7000001", "A")])
    raw = out.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw


def test_refuses_to_write_inside_the_repo(tmp_path):
    repo = tmp_path / "repo"
    with pytest.raises(crn_file.CrnFileError, match="CRN_OUT_IN_REPO"):
        crn_file.build(_demo(tmp_path / "d.csv", "100"), _xw(tmp_path / "x.csv", []), repo / "x" / "crn.csv", repo=repo)


def test_missing_crosswalk_column_fails_loud(tmp_path):
    bad = tmp_path / "x.csv"
    bad.write_text("pm_patient_id,mrn\n100,1\n", encoding="utf-8")
    with pytest.raises(crn_file.CrnFileError, match="CRN_CROSSWALK_COLUMNS"):
        crn_file.build(_demo(tmp_path / "d.csv", "100"), bad, tmp_path / "o.csv", repo=tmp_path / "repo")
