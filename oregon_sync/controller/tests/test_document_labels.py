"""Unit tests for oregon_sync/controller/document_labels.py: the athena Internal Notes of files that belong to a visit document
('Related to Office Visit: <PM appointment type> <MM/DD/YYYY> - <file title>'; ONA 12/24: keep ONA's names, never
'Progress Note'). Synthetic rows only (TESTPATIENT ids).
   py -m pytest oregon_sync/controller/tests/test_document_labels.py -q"""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from oregon_sync.controller import document_labels as dl
from oregon_sync.controller.row_hash import LoadError

APPT_COLUMNS = ["Appointment ID", "Client Record Number", "DOB", "Legal Sex", "Appointment Date", "Start Time", "Duration",
                "Provider Name", "Doctor", "Resource", "Appointment Type", "Department", "Status", "Canceled", "PM Visit ID"]


def appt(pm="TP-1001", date="05/02/2024", start="09:00", kind="Follow Up", canceled="N") -> dict[str, str]:
    row = dict.fromkeys(APPT_COLUMNS, "")
    row.update({"Client Record Number": pm, "Appointment Date": date, "Start Time": start, "Appointment Type": kind,
                "Canceled": canceled})
    return row


def write_appts(path: Path, rows: list[dict[str, str]], columns=APPT_COLUMNS) -> Path:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, columns, lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def doc(doc_type="Office Visit", note="Office Visit 05/02/2024 - Follow up visit", title="NCV EMG report",
        date="05/02/2024 10:30", pm="TP-1001") -> dict[str, str]:
    return {"src_doc_type": doc_type, "Internal Notes/Description": note, "src_attachment_title": title,
            "Document Date/Time": date, "Client Record Number 1": pm}


def test_a_visit_file_is_labelled_with_the_pm_appointment_type_and_date():
    types = dl.AppointmentTypes({("TP-1001", "05/02/2024"): ("Follow Up",)})
    assert dl.label(doc(), types) == "Related to Office Visit: Follow Up 05/02/2024 - NCV EMG report"


def test_without_an_appointment_that_day_the_label_has_type_and_date_only():
    assert dl.label(doc(), dl.AppointmentTypes({})) == "Related to Office Visit: 05/02/2024 - NCV EMG report"


def test_two_appointment_types_on_one_day_are_both_named_in_start_time_order(tmp_path):
    path = write_appts(tmp_path / "appts.csv", [appt(start="13:00", kind="EEG"), appt(start="09:00", kind="Follow Up"),
                                                 appt(start="15:00", kind="EEG")])
    types = dl.AppointmentTypes.from_csv(path)
    assert dl.label(doc(), types) == "Related to Office Visit: Follow Up / EEG 05/02/2024 - NCV EMG report"


def test_canceled_appointments_are_not_used(tmp_path):
    path = write_appts(tmp_path / "appts.csv", [appt(kind="New Patient", canceled="Y")])
    assert dl.label(doc(), dl.AppointmentTypes.from_csv(path)) == "Related to Office Visit: 05/02/2024 - NCV EMG report"


@pytest.mark.parametrize("doc_type", ["Telehealth", "Office Procedure", "Consult", "Clinic Consult", "Virtual Check In"])
def test_every_visit_type_keeps_its_own_name(doc_type):
    types = dl.AppointmentTypes({("TP-1001", "05/02/2024"): ("Botox",)})
    row = doc(doc_type=doc_type, note=f"{doc_type} - injection record")
    assert dl.label(row, types) == f"Related to {doc_type}: Botox 05/02/2024 - NCV EMG report"


def test_without_a_file_title_the_document_summary_is_kept():
    row = doc(title="", note="Office Visit 05/02/2024 - Follow up visit")
    assert dl.label(row, dl.AppointmentTypes({})) == "Related to Office Visit: 05/02/2024 - Follow up visit"


def test_without_title_or_summary_the_label_ends_at_the_date():
    row = doc(title="", note="Office Visit 05/02/2024")
    assert dl.label(row, dl.AppointmentTypes({})) == "Related to Office Visit: 05/02/2024"


def test_the_words_progress_note_never_appear_for_a_visit_file():
    types = dl.AppointmentTypes({("TP-1001", "05/02/2024"): ("Follow Up",)})
    assert "Progress Note" not in dl.label(doc(title="", note="Office Visit 05/02/2024"), types)


@pytest.mark.parametrize("doc_type", ["Lab Report", "Phone Note", "", "External Other"])
def test_other_documents_keep_their_internal_note(doc_type):
    row = doc(doc_type=doc_type, note="Lab Report - CBC result")
    assert dl.label(row, dl.AppointmentTypes({})) == "Lab Report - CBC result"


def test_the_label_is_cut_to_athena_4000_characters():
    row = doc(title="x" * 5000)
    assert len(dl.label(row, dl.AppointmentTypes({}))) == 4000


def test_an_appointments_file_without_the_needed_columns_is_refused(tmp_path):
    path = write_appts(tmp_path / "appts.csv", [appt()], columns=["Client Record Number", "Appointment Date"])
    with pytest.raises(LoadError) as err:
        dl.AppointmentTypes.from_csv(path)
    assert err.value.code == "APPOINTMENT_COLUMNS_MISSING"


def test_blank_appointment_types_are_skipped(tmp_path):
    path = write_appts(tmp_path / "appts.csv", [appt(kind=""), appt(start="10:00", kind="Follow Up")])
    assert dl.AppointmentTypes.from_csv(path).types("TP-1001", "05/02/2024") == ("Follow Up",)


def note_doc(doc_type="Office Visit", fmt="rtf") -> dict[str, str]:
    row = doc(doc_type=doc_type, title="")
    row["src_note_format"] = fmt          # an extract_note_text row: the visit's own progress note
    return row


def test_a_visit_progress_note_is_labelled_as_natalie_asked():
    types = dl.AppointmentTypes({("TP-1001", "05/02/2024"): ("Follow Up",)})
    assert dl.label(note_doc(), types) == "Office Visit: Follow Up 05/02/2024"      # ONA 12/24: no 'Related to', no summary


def test_a_visit_progress_note_without_an_appointment_that_day_has_type_and_date():
    assert dl.label(note_doc("Office Procedure"), dl.AppointmentTypes({})) == "Office Procedure: 05/02/2024"


def test_a_non_visit_typed_note_keeps_its_internal_note():
    assert dl.label(note_doc("Phone Note"), dl.AppointmentTypes({})) == "Office Visit 05/02/2024 - Follow up visit"
