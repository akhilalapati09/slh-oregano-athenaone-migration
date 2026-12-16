"""Stage 3 encounter PDF: what goes on the page and the report; Word itself is replaced by a recorder. Synthetic."""
import csv
import hashlib
import json

import pytest

from oregon_sync.tools import encounter_pdf as ep
from oregon_sync.tools.encounter_build import part_path
from oregon_sync.tools.tests.test_encounter_build import COLUMNS, part, write_gz

COLS = (*COLUMNS, "Department", "Internal Notes/Description", "print_home_phone", "print_signatures")
RTF = "{\\rtf1\\ansi Chief Complaint: Headache and more text so that this is a real note for the kind rule}"
BLOCK = "____\nExternal Attachment:\n  Type: Image\n  Comment: scan\n"
SIGNED = [{"first": "Sam", "middle": "", "last": "Signer", "suffix": "MD", "time": "03/14/2025 14:05:09"}]


class Recorder:
    def __init__(self, fail=()):
        self.pages, self.fail = [], set(fail)

    def render(self, page, out):
        if page.document_id in self.fail:
            raise RuntimeError("word")
        self.pages.append(page)
        out.write_bytes(b"%PDF-")


def note(doc="900", text=RTF, **over):
    row, text = part(doc, text=text, **{"src_note_format": "rtf", **{k: v for k, v in over.items() if k != "row"}})
    return {"Department": "Oregon Clinic", "Internal Notes/Description": "Office Visit 03/14/2025 - Follow up",
            "print_home_phone": "5415550100", "print_signatures": json.dumps(SIGNED), **row, **over.get("row", {})}, text


@pytest.fixture
def run(tmp_path):
    def _run(*notes, pm=None, renderer=None, locations=None, attached=None):
        folder = tmp_path / "notes"
        write_gz(folder / "b1" / "documents.csv.gz", COLS, [r for r, _t in notes])
        (folder / "parts").mkdir(exist_ok=True)
        for r, t in notes:
            if t:
                part_path(folder, r).write_bytes(t.encode())
        renderer = renderer or Recorder()
        places = {"5": ep.Location("Clinic 1 Main St  Springfield, OR 97477", "(541) 555-0199")} if locations is None else locations
        counts = ep.build(folder, pm or ep.VisitInsurance([], [], [], []), places, tmp_path / "pdf", renderer, attached=attached)
        with (tmp_path / "pdf" / ep.REPORT_FILE).open(encoding="utf-8", newline="") as fh:
            return counts, {r["document_id"]: r for r in csv.DictReader(fh)}, renderer.pages
    return _run


def test_page_shows_what_the_athenaflow_print_shows(run):
    _c, _r, (page,) = run(note())
    assert page.title == "03/14/2025 - Office Visit: Follow up"
    assert page.home_phone == "Home: (541)555-0100"
    assert page.address == "Clinic 1 Main St  Springfield, OR 97477" and page.location == "Oregon Clinic"
    assert page.signatures == ("Electronically Signed by Sam Signer MD on 03/14/2025 at 2:05 PM",)


def test_addendum_is_printed_after_the_note(run):
    add_row, add_text = part(part_id="901", text="Late lab result.")
    _c, _r, (page,) = run(note(), ({**note()[0], **add_row}, add_text))
    assert page.rtf_parts[0] == RTF and page.text_parts == ("Late lab result.",)


def test_empty_note_still_gives_a_pdf(run):
    row, _ = note(row={"status": "rejected", "reason": "NOTE_EMPTY", "src_note_format": ""})
    counts, report, pages = run((row, ""))
    assert report["900"]["status"] == "PDF" and len(pages) == 1 and counts["pdf"] == 1


def test_attached_file_already_in_s3_is_the_encounter_pdf_and_nothing_is_rendered(run):
    counts, report, pages = run(note(text=BLOCK, src_note_format="txt"), attached={"900": ["p/77/900_a.pdf", "p/77/900_b.tif"]})
    assert (report["900"]["status"], report["900"]["s3_keys"]) == ("ATTACHED_FILE", "p/77/900_a.pdf | p/77/900_b.tif")
    assert not pages and counts["attached_file"] == 1


def test_pointer_whose_file_is_not_in_s3_is_reported_not_passed_as_done(run):
    counts, report, pages = run(note(text=BLOCK, src_note_format="txt"))
    assert (report["900"]["status"], report["900"]["reason"]) == ("FAILED", "ATTACHED_FILE_NOT_IN_S3")
    assert not pages and counts["failed"] == 1


def test_typed_note_is_rendered_even_when_it_also_has_an_attached_file(run):
    _c, report, pages = run(note(), attached={"900": ["p/77/900_a.pdf"]})
    assert report["900"]["status"] == "PDF" and len(pages) == 1


def test_attached_files_are_the_uploaded_files_of_the_stage_2_extract(tmp_path):
    cols = ("src_document_id", "s3_key", "status")
    write_gz(tmp_path / "run" / "b1" / "documents.csv.gz", cols, [
        {"src_document_id": "1", "s3_key": "a.pdf", "status": "uploaded"},
        {"src_document_id": "1", "s3_key": "b.pdf", "status": "uploaded"},
        {"src_document_id": "2", "s3_key": "", "status": "failed"}])
    write_gz(tmp_path / "again" / "b1" / "documents.csv.gz", cols, [
        {"src_document_id": "1", "s3_key": "a.pdf", "status": "uploaded"}])
    assert ep.attached_files([tmp_path]) == {"1": ["a.pdf", "b.pdf"]}


def test_one_word_fault_does_not_stop_the_others(run):
    counts, report, _p = run(note("1"), note("2"), renderer=Recorder(fail={"1"}))
    assert report["1"]["reason"] == "RENDER_ERROR:RuntimeError" and report["2"]["status"] == "PDF"
    assert (counts["notes"], counts["pdf"], counts["failed"]) == (2, 1, 1)


def test_missing_print_fields_and_unknown_location_are_flagged_not_hidden(run):
    _c, report, _p = run(note(row={"print_signatures": "", "print_home_phone": ""}), locations={})
    assert report["900"]["missing"] == "signatures home_phone address insurance"


# ---------- insurance of the visit ----------

def insurance(*visits):
    return ep.VisitInsurance(
        [{"PatientProfileId": "1", "PatientId": "77"}],
        [{"PatientProfileId": "1", "Visit": v, "PrimaryInsuranceCarriersId": c, "PrimaryPICarrierId": "8"} for v, c in visits],
        [{"InsuranceCarriersId": "10", "Name": "Medicare "}, {"InsuranceCarriersId": "11", "Name": "Other"}],
        [{"PatientInsuranceId": "8", "GroupId": "G1"}])


def test_insurance_is_the_one_of_the_visit_day():
    assert insurance(("2025-03-14 09:30:00", "10")).line("77", "03/14/2025") == "Ins: Medicare (10)  Grp: G1"


def test_no_insurance_when_the_day_has_no_visit():
    assert insurance(("2025-03-13 09:30:00", "10")).line("77", "03/14/2025") == ""


def test_two_visits_with_the_same_carrier_are_not_ambiguous():
    assert insurance(("2025-03-14 09:30:00", "10"), ("2025-03-14 15:00:00", "10")).line("77", "03/14/2025")


def test_two_visits_with_different_carriers_print_none_rather_than_a_guess():
    assert insurance(("2025-03-14 09:30:00", "10"), ("2025-03-14 15:00:00", "11")).line("77", "03/14/2025") == ""


# ---------- text ----------

def test_rtf_keeps_characters_outside_ascii():
    assert ep.rtf_bytes("{\\rtf1 5\u2009\u00b5g \u2265 \U0001F600}") == b"{\\rtf1 5\\u8201?\\u181?g \\u8805? \\u-10179?\\u-8704?}"


@pytest.mark.parametrize("value,shown", [("5415550100", "(541)555-0100"), ("541-555-0100", "(541)555-0100"), ("x12", "x12"), ("", "")])
def test_phone_text(value, shown):
    assert ep.phone_text(value) == shown


def test_file_name_is_the_patient_date_and_note(run, tmp_path):
    run(note())
    assert [p.name for p in (tmp_path / "pdf").glob("*.pdf")] == ["77_20250314_900.pdf"]


def test_changed_note_file_is_not_printed(run):
    _c, report, pages = run(note(sha256=hashlib.sha256(b"other").hexdigest()))
    assert (report["900"]["status"], report["900"]["reason"], pages) == ("FAILED", "SHA_MISMATCH", [])
