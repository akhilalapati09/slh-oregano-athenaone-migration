"""Document review manifest (ONA lead, mapping sheet #12 / #13): documents that need the practice's attention before they
can move - not signed, or a date athena cannot take. Synthetic data only.
   python -m pytest oregon_sync/tools/tests/test_document_review.py -q"""
from __future__ import annotations

import csv
import gzip
from pathlib import Path

import pytest

from oregon_sync.tools import athena_clinical as ac
from oregon_sync.tools import document_review as dr

S09_HEADER = ["Record Number Category 1", "Client Record Number 1", "Last Name", "First Name", "DOB", "Legal Sex",
              "Department", "Document Date/Time", "Document Category", "Internal Notes/Description", "Notes",
              "src_ehr_mrn", "src_document_id", "src_doc_type", "src_category", "src_status", "src_visible_doc_id",
              "src_db_created", "practice_owned", "include_flag", "exclude_reason", "src_confidentiality"]
PM_HEADER = ["Last Name", "First Name", "Middle Name", "Legal Sex", "DOB", "Record Number Category 1",
             "Client Record Number 1"]
AS_OF = "12/04/2026"


def doc(sdid="1", pm="PM1", status="S", date="03/14/2024 10:00", owned="OWNER", category="Clinical Document",
        include="Y", **kw):
    row = {"Record Number Category 1": "Legacy Patient ID", "Client Record Number 1": pm, "Last Name": "EhrLast",
           "First Name": "EhrFirst", "DOB": "01/01/1980", "Legal Sex": "F", "Department": "Clinic A",
           "Document Date/Time": date, "Document Category": category, "Internal Notes/Description": "Office Visit - f/u",
           "Notes": "Owner, Dr", "src_ehr_mrn": "M" + pm, "src_document_id": sdid, "src_doc_type": "Office Visit",
           "src_category": category, "src_status": status, "src_visible_doc_id": "V" + sdid,
           "src_db_created": "03/15/2024 09:00", "practice_owned": owned, "include_flag": include, "exclude_reason": "",
           "src_confidentiality": "0"}
    row.update(kw)
    return row


def write_s09(folder: Path, rows, name="EHR_S09_documents_index.csv.gz") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    with gzip.open(folder / name, "wt", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=S09_HEADER)
        w.writeheader()
        w.writerows(rows)
    return folder


@pytest.fixture
def pm(tmp_path):
    path = tmp_path / "demographicsmatch.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(PM_HEADER)
        w.writerow(["PmLast", "PmFirst", "", "F", "02/02/1980", "Legacy Patient ID", "PM1"])
        w.writerow(["PmTwo", "Two", "", "M", "03/03/1970", "Legacy Patient ID", "PM2"])
    return ac.read_pm_patients(path)


@pytest.mark.parametrize("status,issue", [("U", "UNSIGNED"), ("H", "ON_HOLD"), ("A", "IN_PROGRESS"), ("X", "NOT_SIGNED")])
def test_a_document_not_signed_is_an_issue(status, issue):
    assert dr.issues(doc(status=status, include="N"), AS_OF) == [issue]


@pytest.mark.parametrize("date,issue", [("", "NO_DATE"), ("06/01/1900 00:00", "DATE_BEFORE_1960"),
                                        ("01/02/2027 00:00", "DATE_IN_FUTURE")])
def test_a_date_athena_cannot_take_is_an_issue(date, issue):
    assert dr.issues(doc(date=date), AS_OF) == [issue]


def test_a_signed_dated_document_needs_nothing_and_today_is_not_the_future():
    assert dr.issues(doc(), AS_OF) == []
    assert dr.issues(doc(date="12/04/2026 23:59"), AS_OF) == []
    assert dr.issues(doc(date="01/01/1960 00:00"), AS_OF) == []


def test_both_problems_on_one_document_are_both_listed():
    assert dr.issues(doc(status="U", include="N", date="01/02/2027 00:00"), AS_OF) == ["UNSIGNED", "DATE_IN_FUTURE"]


@pytest.mark.parametrize("change", [{"owned": "N"}, {"category": "DROP"}, {"category": "SKIP"}, {"category": "APPEND"},
                                    {"category": "UNMAPPED"}])
def test_documents_that_would_not_move_anyway_are_not_for_review(change):
    assert dr.issues(doc(status="U", include="N", **change), AS_OF) == []


def test_every_issue_has_guidance():
    assert set(dr.GUIDANCE) == set(dr.ISSUES) and all(dr.GUIDANCE.values())


def test_build_writes_the_manifest_with_pm_details_and_a_counts_only_summary(tmp_path, pm):
    raw = write_s09(tmp_path / "raw" / "b0001", [
        doc("1", status="U", include="N"), doc("2"), doc("3", pm="PM2", date="06/01/1900 00:00"),
        doc("4", pm="PM9", status="U", include="N"),                                        # not in the PM load
        doc("5", owned="N", status="U", include="N")])                                      # not Neurology's
    counts = dr.build([raw.parent], tmp_path / "out", pm, AS_OF)
    with open(tmp_path / "out" / dr.MANIFEST, encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0]) == list(dr.MANIFEST_COLUMNS)
    assert [(r["Issue"], r["athenaFlow document ID"]) for r in rows] == [("UNSIGNED", "V1"), ("DATE_BEFORE_1960", "V3")]
    first = rows[0]
    assert (first["Last name"], first["First name"], first["DOB"]) == ("PmLast", "PmFirst", "02/02/1980")   # PM is master
    assert first["What to do"] == dr.GUIDANCE["UNSIGNED"] and first["Your action"] == ""
    assert counts == {"documents": 5, "for_review": 2, "not_in_pm_load": 1, "UNSIGNED": 1, "DATE_BEFORE_1960": 1}
    with open(tmp_path / "out" / dr.SUMMARY, encoding="utf-8") as fh:
        text = fh.read()
    assert "PmLast" not in text and "V1" not in text and "UNSIGNED" in text


def test_build_reads_every_batch_and_stops_without_s09(tmp_path, pm):
    write_s09(tmp_path / "raw" / "b0001", [doc("1", status="U", include="N")])
    write_s09(tmp_path / "raw" / "b0002", [doc("2", pm="PM2", status="H", include="N")])
    assert dr.build([tmp_path / "raw"], tmp_path / "out", pm, AS_OF)["for_review"] == 2
    with pytest.raises(ac.BuildError, match="NO_S09"):
        dr.build([tmp_path / "empty"], tmp_path / "out2", pm, AS_OF)


def test_cli_prints_counts_only(tmp_path, capsys):
    write_s09(tmp_path / "raw" / "b0001", [doc("1", status="U", include="N")])
    pm_file = tmp_path / "pm.csv"
    with pm_file.open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows([PM_HEADER, ["PmLast", "PmFirst", "", "F", "02/02/1980", "Legacy Patient ID", "PM1"]])
    assert dr.main(["--in", str(tmp_path / "raw"), "--out", str(tmp_path / "out"), "--pm-patients", str(pm_file),
                    "--as-of", AS_OF]) == 0
    printed = capsys.readouterr().out
    assert "for_review 1" in printed and "PmLast" not in printed and "V1" not in printed
