"""extract_note_text with pdf=true: the encounter PDF is built on the client machine and uploaded next to the note text.
Synthetic notes; the database and S3 are fakes, the PDF is real."""
from __future__ import annotations

import io

import pytest
from pypdf import PdfReader

from oregon_sync.agent import note_pdf
from oregon_sync.agent.sources.ehr import EhrSourceError
from oregon_sync.agent.tests.test_extract_ehr_images_and_notes import CLIENT, PRINT, FakeEhr, _ctx, _doc, _part, _run
from oregon_sync.agent.tests.test_handlers import FakeUploader
from oregon_sync.common import keys

RTF = "{\\rtf1\\ansi Chief Complaint: a headache that is long enough to be a real note for the kind rule\\par}"
POINTER = "____________________\r\nExternal Attachment:\r\n  Type: Image\r\n  Comment: scan\r\n"
PLACES = {"5": ["Clinic 1 Main St", "(555) 010-0199"]}
PDF_CELLS = ("pdf_status", "pdf_reason", "pdf_missing")


def doc(number, **over):
    return _doc(number) | {"First Name": "Ann", "Legal Sex": "F", "Department": "Oregon Clinic", "src_ehr_mrn": "777",
                           "src_location_id": "5", "Internal Notes/Description": "Follow up"} | over


def key(number):
    return keys.patient_document_key(CLIENT, "TP-1001", number, "encounter.pdf")


def run(tmp_path, notes, prints=None, **params):
    uploader = FakeUploader()
    ehr = FakeEhr(s09=[doc(n) for n in notes], notes={n: [("0", n, t)] for n, t in notes.items()},
                  prints={n: PRINT for n in notes} if prints is None else prints)
    params = {"pdf": True, "locations": PLACES, **params}
    return _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=list(notes), **params), uploader


def test_pdf_is_uploaded_next_to_the_note_text(tmp_path):
    result, up = run(tmp_path, {"301": RTF})
    text = PdfReader(io.BytesIO(up.files[key("301")])).pages[0].extract_text()
    for shown in ("Chief Complaint", "Ann Q TESTPATIENT", "Clinic 1 Main St", "Ins: Medicare (10)", "December 2, 2026",
                  "Electronically Signed by Testa N Provider MD on 06/08/2017 at 3:52 PM"):
        assert shown in text
    (row,) = _part(up, "note_text")
    assert row["pdf_s3_key"] == key("301") and len(row["pdf_sha256"]) == 64 and row["pdf_status"] == "uploaded"
    assert result.status == "ok" and result.counts["pdf"] == 1 and result.counts["pdf_failed"] == 0


def test_without_the_switch_no_pdf_is_made(tmp_path):
    result, up = run(tmp_path, {"301": RTF}, pdf=False)
    assert key("301") not in up.files and "pdf" not in result.counts and _part(up, "note_text")[0]["pdf_status"] == ""


def test_note_that_points_to_an_attached_file_gets_no_second_pdf(tmp_path):
    result, up = run(tmp_path, {"301": POINTER})
    assert key("301") not in up.files and result.counts["pdf"] == 0
    assert [_part(up, "note_text")[0][c] for c in PDF_CELLS] == ["attached_file", "", ""]


def test_note_without_its_print_fields_gets_no_incomplete_pdf(tmp_path):
    result, up = run(tmp_path, {"301": RTF}, prints={"301": EhrSourceError("EHR_NOTE_PRINT_READ_FAILED", "S10")})
    assert key("301") not in up.files and result.counts["pdf_failed"] == 1 and result.counts["uploaded"] == 1
    assert [_part(up, "note_text")[0][c] for c in PDF_CELLS] == ["failed", "NOTE_PRINT_FAILED", ""]


def test_one_note_that_cannot_be_rendered_does_not_stop_the_others(tmp_path, monkeypatch):
    real = note_pdf.PdfRenderer.render

    def render(self, page, out):
        if page.document_id == "301":
            raise ValueError("TESTPATIENT")
        real(self, page, out)
    monkeypatch.setattr(note_pdf.PdfRenderer, "render", render)
    result, up = run(tmp_path, {"301": RTF, "302": RTF})
    assert key("301") not in up.files and key("302") in up.files
    assert (result.status, result.counts["pdf"], result.counts["pdf_failed"], result.counts["uploaded"]) == ("partial", 1, 1, 2)
    assert [(i.ref, i.reason) for i in result.items] == [("301:pdf", "PDF_RENDER_FAILED")]


def test_missing_print_details_are_reported(tmp_path):
    _result, up = run(tmp_path, {"301": RTF}, prints={"301": PRINT | {"filed": []}}, locations={})
    assert _part(up, "note_text")[0]["pdf_missing"] == "address"


def test_running_again_gives_the_same_file(tmp_path):
    (_a, first), (_b, second) = run(tmp_path / "1", {"301": RTF}), run(tmp_path / "2", {"301": RTF})
    assert first.files[key("301")] == second.files[key("301")]


@pytest.mark.parametrize("params", [{"pdf": "yes"}, {"locations": ["5"]}, {"locations": {"x": ["a", "b"]}}, {"locations": {"5": ["a"]}},
                                    {"locations": {"5": ["a", 1]}}])
def test_bad_parameters_are_refused(tmp_path, params):
    result, up = run(tmp_path, {"301": RTF}, **params)
    assert result.error_code == "BAD_PARAMS" and not up.files




class PlacesEhr(FakeEhr):
    """FakeEhr that also answers ehr.locations() (the EHR location table)."""

    def __init__(self, *a, places=None, **kw):
        super().__init__(*a, **kw)
        self.places = places

    def locations(self):
        self.calls.append("locations")
        if isinstance(self.places, Exception):
            raise self.places
        return dict(self.places or {})


def run_places(tmp_path, notes, places, **params):
    uploader = FakeUploader()
    ehr = PlacesEhr(s09=[doc(n, src_location_id="9") for n in notes], notes={n: [("0", n, t)] for n, t in notes.items()},
                    prints={n: PRINT for n in notes}, places=places)
    params = {"pdf": True, "locations": PLACES, **params}
    return _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=list(notes), **params), uploader, ehr


def test_a_clinic_missing_from_the_command_comes_from_the_ehr_location_table(tmp_path):
    # user 12/28: notes of a 4th clinic had no address - every location of care is read from the EHR (LOCREG)
    from oregon_sync.agent.note_page import Location
    _result, up, ehr = run_places(tmp_path, {"301": RTF}, {"9": Location("9 Other Rd  Town, OR 97000", "(555) 010-0900")})
    text = PdfReader(io.BytesIO(up.files[key("301")])).pages[0].extract_text()
    assert "9 Other Rd" in text and "address" not in _part(up, "note_text")[0]["pdf_missing"]
    assert ehr.calls.count("locations") == 1                                   # read once per command


def test_the_command_locations_override_the_ehr_ones(tmp_path):
    from oregon_sync.agent.note_page import Location
    _result, up, _ehr = run_places(tmp_path, {"301": RTF}, {"9": Location("EHR address", "1")},
                                   locations={"9": ["Given address", "2"]})
    assert "Given address" in PdfReader(io.BytesIO(up.files[key("301")])).pages[0].extract_text()


def test_the_ehr_locations_are_not_read_without_the_pdf_switch(tmp_path):
    _result, _up, ehr = run_places(tmp_path, {"301": RTF}, {}, pdf=False)
    assert "locations" not in ehr.calls


def test_a_location_table_fault_fails_the_command_with_a_code(tmp_path):
    result, up, _ehr = run_places(tmp_path, {"301": RTF}, EhrSourceError("EHR_LOCATIONS_READ_FAILED", "locations"))
    assert result.status == "failed" and not up.files


CDA = (b'<?xml version="1.0"?><ClinicalDocument xmlns="urn:hl7-org:v3"><title>Imaging Report</title>'
       b'<effectiveTime value="20240502"/><component><structuredBody><component><section><title>Impression</title>'
       b'<text><paragraph>No acute findings in the synthetic study.</paragraph></text></section></component>'
       b'</structuredBody></component></ClinicalDocument>')


def run_data2(tmp_path, data2):
    uploader = FakeUploader()
    ehr = FakeEhr(s09=[doc("301")], data2={"301": data2}, prints={"301": PRINT})
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=["301"], pdf=True, locations=PLACES)
    return result, uploader


def test_an_xml_note_gets_a_pdf_with_its_text_and_the_print_header(tmp_path):
    result, up = run_data2(tmp_path, [CDA])
    text = PdfReader(io.BytesIO(up.files[key("301")])).pages[0].extract_text()
    for shown in ("Imaging Report", "Impression", "No acute findings in the synthetic study.", "Ann Q TESTPATIENT"):
        assert shown in text
    (row,) = _part(up, "note_text")
    assert (row["src_note_format"], row["pdf_status"]) == ("xml", "uploaded") and row["pdf_s3_key"] == key("301")
    assert up.files[keys.patient_document_key(CLIENT, "TP-1001", "301", "note.xml")] == CDA       # stored copy as it is
    assert result.counts["pdf"] == 1 and result.status == "ok"


def test_an_xml_note_that_is_not_a_cda_document_fails_its_pdf_only(tmp_path):
    result, up = run_data2(tmp_path, [b"<Report>x</Report>"])
    (row,) = _part(up, "note_text")
    assert (row["status"], row["pdf_status"], row["pdf_reason"]) == ("uploaded", "failed", "XML_UNREADABLE")
    assert key("301") not in up.files and result.counts["pdf_failed"] == 1


def test_plain_text_held_in_docdata2_gets_a_pdf_too(tmp_path):
    result, up = run_data2(tmp_path, [b"Plain synthetic report text for the PDF."])
    assert "Plain synthetic report text" in PdfReader(io.BytesIO(up.files[key("301")])).pages[0].extract_text()
    assert result.counts["pdf"] == 1


@pytest.mark.parametrize(("limit", "value", "reason"), [("MAX_PAGES", 0, "OVER_PAGE_LIMIT"),
                                                        ("ATHENA_MAX_BYTES", 10, "OVER_SIZE_LIMIT")])
def test_pdf_over_the_athena_limit_is_uploaded_and_flagged(tmp_path, monkeypatch, limit, value, reason):
    from oregon_sync.agent.sources import document_files
    monkeypatch.setattr(document_files, limit, value)
    result, up = run(tmp_path, {"301": RTF})
    (row,) = _part(up, "note_text")
    assert key("301") in up.files and row["pdf_s3_key"] == key("301")
    assert (row["pdf_status"], row["pdf_reason"]) == ("rejected", reason)
    assert (result.counts["pdf"], result.counts["pdf_rejected"]) == (0, 1)
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("301:pdf", "rejected", reason)]


def test_an_xml_note_that_would_print_short_gets_no_pdf(tmp_path, monkeypatch):
    from oregon_sync.agent import cda_text
    monkeypatch.setattr(cda_text, "_escape", lambda text: text.replace("N", ""))
    result, up = run_data2(tmp_path, [CDA])
    (row,) = _part(up, "note_text")
    assert (row["status"], row["pdf_status"], row["pdf_reason"]) == ("uploaded", "failed", "XML_TEXT_INCOMPLETE")
    assert key("301") not in up.files and result.counts["pdf_failed"] == 1
