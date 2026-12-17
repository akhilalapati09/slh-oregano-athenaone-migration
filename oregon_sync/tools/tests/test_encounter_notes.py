"""Stage 3 encounter notes: note text -> sections, note kind and the v3 encounter JSON. Synthetic text only."""
import pytest

from oregon_sync.common import encounter_notes as en

VISIT = """Visit Type: Follow-up
Chief Complaint: Headache

History of Present Illness:
Headaches three times a month.

Past Medical History:
Asthma

Physical Exam

Gait: normal

Impression & Recommendations:

Problem # 1: Migraine (ICD-10-CM G43.009)
Continue treatment.

Patient Instructions:
Return in 3 months.
"""
STUB = """_______________________________________
External Attachment:
  Type:     Image
  Comment:  scan
"""
BOTOX = """Botox Injection
Indication/Diagnosis: Chronic migraine (G43.709)
Site 1: Frontalis, 10 units
Site 2: Corrugator, 10 units
Total Units of Botox: 20, tolerated without complications
"""


def row(**over):
    base = {"src_document_id": "900", "src_doc_type": "Office Visit", "Document Date/Time": "03/14/2025 09:30",
            "src_owner_pvid": "11", "src_signer_pvid": "12", "src_signed_by": "Signer, Sam", "src_location_id": "5",
            "Client Record Number 1": "77", "Last Name": "TEST", "First Name": "SYNTHETIC", "DOB": "01/01/1980",
            "Legal Sex": "Female"}
    return {**base, **over}


def build(text, addenda=(), problems=(), **over):
    return en.encounter(row(**over), text, list(addenda), list(problems), "Owner, Olive")


# ---------- sections ----------

def test_headings_split_the_note_into_the_athena_sections():
    sec = en.split_sections(VISIT).sections
    assert sec["reason_for_visit"] == "Headache"
    assert sec["history_of_present_illness"] == "Headaches three times a month."
    assert sec["physical_findings"] == "Gait: normal"
    assert sec["plan"] == "Return in 3 months."
    assert sec["visit_type"] == "Follow-up"


def test_exam_without_a_heading_starts_at_the_first_exam_label_after_vitals():
    text = "History of Present Illness:\nTremor.\n\nVital Signs:\nWeight: 150\nMental Status: alert\nGait: steady\n"
    assert en.split_sections(text).sections["physical_findings"] == "Mental Status: alert\nGait: steady"


def test_vitals_are_not_put_in_any_section():
    text = "History of Present Illness:\nTremor.\nVital Signs:\nWeight: 150\n"
    assert "150" not in " ".join(en.split_sections(text).sections.values())


def test_exam_heading_is_the_physical_exam():
    assert en.split_sections("Chief Complaint: pain\nExam:\nStrength 5/5\n").sections["physical_findings"] == "Strength 5/5"


def test_imaging_impression_inside_the_history_stays_in_the_history():
    text = ("History of Present Illness:\nMRI brain report\nIMPRESSION:\nNo acute finding.\nPast Medical History:\nAsthma\n"
            "Physical Exam:\nNormal\nImpression & Recommendations:\nMigraine\n")
    sec = en.split_sections(text).sections
    assert sec["history_of_present_illness"] == "MRI brain report\nIMPRESSION:\nNo acute finding."
    assert sec["assessment"] == "Migraine"


def test_impression_after_the_exam_is_the_assessment():
    sec = en.split_sections("Physical Exam:\nNormal\nImpression:\nMigraine\n").sections
    assert sec["assessment"] == "Migraine"


def test_text_before_the_first_heading_is_reported_as_unplaced():
    found = en.split_sections("Seen with daughter today.\nChief Complaint: pain\n")
    assert found.unplaced == "Seen with daughter today."


def test_history_typed_under_the_chief_complaint_is_the_history():
    sec = en.split_sections("Chief Complaint: Seizure follow-up\nLast seen in May.\n\nNo events since.\nImpression:\nStable\n").sections
    assert sec["reason_for_visit"] == "Seizure follow-up"
    assert sec["history_of_present_illness"] == "Last seen in May.\n\nNo events since."


def test_reason_of_several_lines_is_kept_whole_when_the_note_has_a_history():
    sec = en.split_sections("Chief Complaint: Seizure\nand headache\nHistory of Present Illness:\nStable.\n").sections
    assert sec["reason_for_visit"] == "Seizure\nand headache"


# ---------- kind ----------

@pytest.mark.parametrize("doc_type,text,kind", [
    ("Office Visit", VISIT, "SECTIONS"),
    ("Office Visit", STUB, "ATTACHMENT"),
    ("Office Procedure", STUB, "ATTACHMENT"),
    ("Office Procedure", BOTOX, "PROCEDURE"),
    ("Office Visit", "Patient called to say the new dose works well and asked for a refill of it.", "TEXT_ONLY"),
    ("Office Visit", "No show.", "EMPTY"),
    ("Office Visit", "", "EMPTY"),
])
def test_note_kind(doc_type, text, kind):
    assert en.note_kind(doc_type, text, en.split_sections(text).sections) == kind


def test_text_next_to_an_attachment_pointer_is_not_dropped_as_a_stub():
    text = "Patient seen for a long discussion of surgery options, wants to wait until spring.\n" + STUB
    assert en.note_kind("Office Visit", text, {}) == "TEXT_ONLY"


def test_the_import_stamp_of_a_scan_is_not_note_text():
    text = "Imported By: Synthetic Importer-Person 03/14/2019 09:30:15\n" + STUB
    assert en.note_kind("Consult", text, {}) == "ATTACHMENT"


# ---------- encounter JSON ----------

def test_encounter_envelope():
    e = build(VISIT)
    assert (e["encounterId"], e["encounterDate"]) == ("900", "03/14/2025")
    notes = e["encounterNotes"]
    assert notes["encounter_details"] == {"date": "03/14/2025 09:30", "provider": "Owner, Olive", "type": "Follow-up"}
    assert notes["patient_info"]["id"] == "77" and notes["patient_info"]["sex"] == "female"


def test_diagnoses_come_from_the_problem_lines():
    assert build(VISIT)["encounterNotes"]["assessment"]["parsed"] == ["Migraine (ICD-10-CM G43.009)"]


def test_diagnoses_fall_back_to_the_problems_entered_in_the_note():
    coded = [{"Problem Note": "Migraine", "src_code": "x", "ICD-10 Codes": "G43.009", "Problem Code": "1", "include_flag": "Y"},
             {"Problem Note": "Other", "src_code": "y", "ICD-10 Codes": "R51", "Problem Code": "2", "include_flag": "N"}]
    text = "Chief Complaint: pain\nImpression:\nMigraine, stable.\n"
    assert build(text, problems=coded)["encounterNotes"]["assessment"]["parsed"] == ["Migraine (G43.009)"]


def test_empty_review_of_systems_keeps_parsed_empty_so_v3_marks_it_not_applicable():
    assert build(VISIT)["encounterNotes"]["review_of_systems"] == {"raw": "", "parsed": {}}


def test_exam_is_whole_text_not_parsed():
    assert build(VISIT)["encounterNotes"]["physical_findings"]["parsed"] == {"free text": "Gait: normal"}


def test_vitals_are_never_filled():
    assert set(build(VISIT)["encounterNotes"]["vitals"].values()) == {""}


def test_procedure_note_keeps_its_diagnosis_and_full_text():
    a = build(BOTOX, src_doc_type="Office Procedure")["encounterNotes"]["assessment"]
    assert a["parsed"] == ["Chronic migraine (G43.709)"]
    assert "Site 2: Corrugator, 10 units" in a["raw"]


def test_procedure_diagnosis_repeated_per_order_is_listed_once():
    text = BOTOX + "Diagnosis: Chronic migraine (G43.709)\nDiagnosis: Dystonia (G24.9)\n"
    assert build(text, src_doc_type="Office Procedure")["encounterNotes"]["assessment"]["parsed"] == [
        "Chronic migraine (G43.709)", "Dystonia (G24.9)"]


@pytest.mark.parametrize("text", [STUB, "", "Patient called to say the new dose works well and asked for a refill of it."])
def test_attachment_empty_and_free_text_notes_still_give_an_encounter_with_empty_sections(text):
    e = build(text)
    assert e["encounterId"] == "900"
    assert all(not e["encounterNotes"][k]["raw"] for k in en.WANTED)


def test_addenda_are_kept_apart_from_the_note():
    e = build(VISIT, addenda=[("901", "Lab result reviewed with patient."), ("902", "  ")])
    assert e["source"]["addenda"] == [{"document_id": "901", "raw": "Lab result reviewed with patient."}]
    assert e["encounterNotes"]["plan"]["raw"] == "Return in 3 months."


def test_unplaced_text_is_carried_in_the_source_block():
    assert build("Seen with daughter today.\n" + VISIT)["source"]["unplaced_text"] == "Seen with daughter today."


@pytest.mark.parametrize("text", [STUB, "", "Patient called to say the new dose works well and asked for a refill of it."])
def test_coded_problems_do_not_fill_a_note_without_sections(text):
    coded = [{"Problem Note": "Migraine", "src_code": "x", "ICD-10 Codes": "G43.009", "Problem Code": "1", "include_flag": "Y"}]
    assert build(text, problems=coded)["encounterNotes"]["assessment"]["parsed"] == []


def test_dictated_consult_history_is_the_history_of_present_illness():
    got = en.split_sections("PROGRESS NOTE\nHISTORY:  Follow up of headache.\nStill daily.\nIMPRESSION:  Migraine.")
    assert got.sections == {"history_of_present_illness": "Follow up of headache.\nStill daily.", "assessment": "Migraine."}


def test_history_line_without_text_is_not_a_heading():
    got = en.split_sections("Chief Complaint: Injection\nHistory of Present Illness: Spasm.\nHistory\nMore.")
    assert got.sections["history_of_present_illness"] == "Spasm.\nHistory\nMore."


def test_dictated_vital_signs_line_does_not_end_the_exam():
    got = en.split_sections("PHYSICAL EXAMINATION:\nVITAL SIGNS:  Stable.\nGENERAL:  Alert.\nIMPRESSION:  Migraine.")
    assert got.sections["physical_findings"] == "VITAL SIGNS:  Stable.\nGENERAL:  Alert."


def test_vital_signs_block_of_a_form_stays_out_of_the_sections():
    got = en.split_sections("Social History: Works.\nVital Signs:\nWeight: 150\nExam\nAlert.")
    assert got.sections == {"social_history": "Works.", "physical_findings": "Alert."}
