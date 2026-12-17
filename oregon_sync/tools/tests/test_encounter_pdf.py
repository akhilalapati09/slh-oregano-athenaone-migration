"""Stage 3 encounter PDF: what goes on the page and the report; the PDF builder is replaced by a recorder. Synthetic."""
import csv
import hashlib
import json

import pytest

from oregon_sync.agent import note_page as np
from oregon_sync.tools import encounter_pdf as ep
from oregon_sync.tools.encounter_build import part_path
from oregon_sync.tools.tests.test_encounter_build import COLUMNS, part, write_gz

COLS = (*COLUMNS, "Department", "Internal Notes/Description", "print_home_phone", "print_signatures", "print_header",
        "print_filed")
RTF = "{\\rtf1\\ansi Chief Complaint: Headache and more text so that this is a real note for the kind rule}"
BLOCK = "____________________________\nExternal Attachment:\n  Type: Image\n  Comment: scan\n"
RTF_BLOCK = "{\\rtf1\\ansi ____________________________\\par External Attachment:\\par   Type:\\tab Image\\par   Comment:\\tab scan\\par}"
SIGNED = [{"first": "Sam", "middle": "", "last": "Signer", "suffix": "MD", "time": "03/14/2025 14:05:09"}]
HEADER = {"middle": "Q", "work_phone": "(541)555-0111", "insurance": {"name": "Regence Medicare", "plan": "353", "group": "G1"}}
FILED = [{"time": "03/14/2025 16:40:10", "note": "Attachment: scan"}]


class Recorder:
    def __init__(self, fail=()):
        self.pages, self.fail = [], set(fail)

    def render(self, page, out):
        if page.document_id in self.fail:
            raise RuntimeError("fault")
        self.pages.append(page)
        out.write_bytes(b"%PDF-")


def note(doc="900", text=RTF, **over):
    row, text = part(doc, text=text, **{"src_note_format": "rtf", **{k: v for k, v in over.items() if k != "row"}})
    return {"Department": "Oregon Clinic", "Internal Notes/Description": "Office Visit 03/14/2025 - Follow up",
            "print_home_phone": "5415550100", "print_signatures": json.dumps(SIGNED),
            "print_header": json.dumps(HEADER), "print_filed": "[]", **row, **over.get("row", {})}, text


@pytest.fixture
def run(tmp_path):
    def _run(*notes, renderer=None, locations=None, attached=None):
        folder = tmp_path / "notes"
        write_gz(folder / "b1" / "documents.csv.gz", COLS, [r for r, _t in notes])
        (folder / "parts").mkdir(exist_ok=True)
        for r, t in notes:
            if t:
                part_path(folder, r).write_bytes(t.encode())
        renderer = renderer or Recorder()
        places = {"5": ep.Location("Clinic 1 Main St  Springfield, OR 97477", "(541) 555-0199")} if locations is None else locations
        counts = ep.build(folder, places, tmp_path / "pdf", renderer, attached=attached)
        with (tmp_path / "pdf" / ep.REPORT_FILE).open(encoding="utf-8", newline="") as fh:
            return counts, {r["document_id"]: r for r in csv.DictReader(fh)}, renderer.pages
    return _run


def test_page_shows_what_the_athenaflow_print_shows(run):
    _c, _r, (page,) = run(note())
    assert page.title == "03/14/2025 - Office Visit: Follow up"
    assert page.address == "Clinic 1 Main St  Springfield, OR 97477" and page.location == "Oregon Clinic"
    assert page.signatures == ("Electronically Signed by Sam Signer MD on 03/14/2025 at 2:05 PM",)


def test_attachment_block_stored_as_its_own_rtf_goes_after_the_letter_as_text(run):
    _c, _r, (page,) = run(note(text=RTF_BLOCK + RTF))
    assert page.rtf_parts == (RTF,) and page.external
    ((block, _filed),) = page.attachments
    assert "External Attachment:" in block and "\\par" not in block and page.text_parts == ()


def test_every_rtf_body_of_a_note_is_rendered_as_rtf(run):
    second = "{\\rtf1\\ansi Second body}"
    _c, _r, (page,) = run(note(text=RTF + second))
    assert page.rtf_parts == (RTF, second) and page.text_parts == () and not page.external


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


def test_one_render_fault_does_not_stop_the_others(run):
    counts, report, _p = run(note("1"), note("2"), renderer=Recorder(fail={"1"}))
    assert report["1"]["reason"] == "RENDER_ERROR:RuntimeError" and report["2"]["status"] == "PDF"
    assert (counts["notes"], counts["pdf"], counts["failed"]) == (2, 1, 1)


def test_missing_print_fields_and_unknown_location_are_flagged_not_hidden(run):
    _c, report, _p = run(note(row={"print_signatures": "", "print_home_phone": "", "print_header": ""}), locations={})
    assert report["900"]["missing"] == "signatures home_phone address insurance"


# ---------- print fields of the EHR ----------

def test_header_fields_are_the_ones_of_the_ehr(run):
    _c, _r, (page,) = run(note(row={"First Name": "Syn", "Last Name": "Test"}))
    assert page.patient == "Syn Q Test"
    assert page.home_phone == "Home: (541)555-0100 Work: (541)555-0111"
    assert page.insurance == "Ins: Regence  (353) Grp: G1"


@pytest.mark.parametrize("plan,line", [
    ({"name": "Medicare", "plan": "10", "group": ""}, "Ins: Medicare (10)"), ({"name": "", "plan": "10", "group": ""}, ""), ({}, "")])
def test_insurance_line(plan, line):
    assert np.insurance_line(plan) == line


def test_signer_is_the_name_stored_at_signing_not_the_current_one(run):
    signed = json.dumps([{**SIGNED[0], "middle": "X", "user": "Sam Signer MD"}])
    _c, _r, (page,) = run(note(row={"print_signatures": signed}))
    assert page.signatures == ("Electronically Signed by Sam Signer MD on 03/14/2025 at 2:05 PM",)


def test_each_attachment_block_gets_its_own_filed_line(run):
    text = "\r\n" + BLOCK + BLOCK.replace("scan", "other") + RTF
    filed = [*FILED, {"time": "03/14/2025 16:41:00", "note": "Attachment: other"}]
    _c, report, (page,) = run(note(text=text, row={"print_filed": json.dumps(filed)}))
    assert [f for _t, f in page.attachments] == ["Filed automatically (without signature) on 03/14/2025 at 4:40 PM",
                                                 "Filed automatically (without signature) on 03/14/2025 at 4:41 PM"]
    assert ["scan" in page.attachments[0][0], "other" in page.attachments[1][0]] == [True, True]
    assert page.external and page.text_parts == () and "filed" not in report["900"]["missing"]


def test_filed_times_that_do_not_fit_the_blocks_are_reported_not_guessed(run):
    filed = json.dumps([{**FILED[0], "note": "Attachment: something else"}])
    _c, report, (page,) = run(note(text=BLOCK + RTF, row={"print_filed": filed}))
    assert [f for _t, f in page.attachments] == [""] and "filed" in report["900"]["missing"].split()


def test_imported_document_keeps_its_text_before_the_block_and_has_no_filed_line(run):
    _c, report, (page,) = run(note(text="Imported By: A User 12/05/2007\n" + BLOCK + RTF))
    assert "filed" not in report["900"]["missing"] and page.text_parts == ()
    assert page.attachments[0][0].startswith("Imported By: A User 12/05/2007\n____")


def test_attachment_block_of_an_addendum_stays_with_the_addendum(run):
    add_row, add_text = part(part_id="901", text="Late result.\n" + BLOCK)
    _c, _r, (page,) = run(note(), ({**note()[0], **add_row}, add_text))
    assert page.external and page.attachments == () and "External Attachment:" in page.text_parts[0]


# ---------- text ----------

@pytest.mark.parametrize("doc_type,description,title", [
    ("Office Visit", "Office Visit 03/14/2025 - Follow up", "Follow up"),
    ("Office Procedure", "Office Procedure - VFT", "VFT"),
    ("Progress Note - Exp", "Progress Note - Exp - Transition", "Transition"),
    ("Office Visit", "Office Visit", "Office Visit"),
    ("Consult", "Consultation - second opinion", "Consultation - second opinion")])
def test_note_title_drops_the_repeated_type(doc_type, description, title):
    assert np.note_title(description, doc_type) == title


@pytest.mark.parametrize("value,shown", [("5415550100", "(541)555-0100"), ("541-555-0100", "(541)555-0100"), ("x12", "x12"), ("", "")])
def test_phone_text(value, shown):
    assert np.phone_text(value) == shown


def test_file_name_is_the_patient_date_and_note(run, tmp_path):
    run(note())
    assert [p.name for p in (tmp_path / "pdf").glob("*.pdf")] == ["77_20250314_900.pdf"]


def test_changed_note_file_is_not_printed(run):
    _c, report, pages = run(note(sha256=hashlib.sha256(b"other").hexdigest()))
    assert (report["900"]["status"], report["900"]["reason"], pages) == ("FAILED", "SHA_MISMATCH", [])
