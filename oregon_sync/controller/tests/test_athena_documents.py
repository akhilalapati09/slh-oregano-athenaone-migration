"""Unit tests for oregon_sync/controller/athena_documents.py: extract_documents metadata parts + S3 verification -> athena
Documents import files (one row per delivered file), an exceptions file without PHI and reconciliation counts.
Synthetic rows only (TESTPATIENT).
   py -m pytest oregon_sync/controller/tests/test_athena_documents.py -q"""
from __future__ import annotations

import csv
import gzip
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

from oregon_sync.controller import athena_documents as ad
from oregon_sync.controller.document_verify import DocRef
from oregon_sync.controller.row_hash import LoadError

REPO = Path(__file__).resolve().parents[3]
BUCKET = "slh-rpa-intg"
IDENTITY = "PLACEHOLDER-IDENTITY"
NOW = datetime(2026, 12, 2, 12, 0)
SHA_A, SHA_B = "a" * 64, "b" * 64
KEY_A = f"migration/Oregon/sync/documents/aa/{SHA_A}.pdf"
KEY_B = f"migration/Oregon/sync/documents/bb/{SHA_B}.tif"
PART_COLUMNS = [
    "Record Number Category 1", "Client Record Number 1", "Last Name", "First Name", "Middle Name", "DOB", "Legal Sex",
    "Department", "Document Date/Time", "Document Category", "Document Label", "Internal Notes/Description", "Notes",
    "src_ehr_mrn", "src_document_id", "src_extref_id", "src_master_document_id", "src_reference_type", "src_file_ref",
    "src_file_extension", "src_doc_type", "src_status", "practice_owned", "include_flag", "exclude_reason",
    "src_owner_pvid", "src_signer_pvid", "src_confidentiality",
    "s3_key", "sha256", "size", "pages", "status", "reason"]


def meta(doc="101", ext="1", key=KEY_A, sha=SHA_A, status="uploaded", reason="", **overrides) -> dict[str, str]:
    row = dict.fromkeys(PART_COLUMNS, "")
    row.update({"Record Number Category 1": "Legacy Patient ID", "Client Record Number 1": "TP-1001",
                "Last Name": "TESTPATIENT", "First Name": "TEST", "DOB": "01/15/1970", "Legal Sex": "F",
                "Department": "TEST CLINIC", "Document Date/Time": "03/04/2020 10:30", "Document Category": "Lab Result",
                "Internal Notes/Description": "Lab Report - CBC\tresult", "Notes": "DOCTOR, TEST",
                "src_document_id": doc, "src_extref_id": ext, "src_file_ref": r"\\server\share\Scan_TESTPATIENT.pdf",
                "include_flag": "Y", "s3_key": key if status == "uploaded" else "", "sha256": sha if status == "uploaded" else "",
                "size": "10" if status == "uploaded" else "", "status": status, "reason": reason})
    row.update(overrides)
    return row


def write_part(path: Path, rows: list[dict[str, str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, PART_COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    return path


def read_csv(path: Path) -> list[list[str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def build(tmp_path, rows, verified=None, **kw):
    part = write_part(tmp_path / "parts" / "b0001" / "documents.csv.gz", rows)
    verified = verified if verified is not None else {KEY_A: "verified", KEY_B: "verified"}
    return ad.build_documents([part], verified, BUCKET, kw.pop("identity", IDENTITY), tmp_path / "load", now=NOW, **kw)


def test_to_row_header_order_and_link():
    row = ad.to_row(meta(), BUCKET, IDENTITY, NOW)
    assert isinstance(row, list) and len(row) == len(ad.HEADERS) == 26
    out = dict(zip(ad.HEADERS, row))
    assert out["Document Link"] == f"s3://{BUCKET}/{KEY_A}" and out["Identity Name"] == IDENTITY
    assert out["Deleted Y/N"] == "N" and out["Patient ID"] == "" and out["SSN"] == "" and out["Address"] == ""
    assert (out["Last Name"], out["DOB"], out["Document Category"], out["Department"]) == (
        "TESTPATIENT", "01/15/1970", "Lab Result", "TEST CLINIC")
    assert out["Internal Notes/Description"] == "Lab Report - CBC result"            # athena: no tab characters
    assert (out["Record Number Category 1"], out["Client Record Number 1"]) == ("Legacy Patient ID", "TP-1001")


def test_headers_are_the_athena_spec():
    sys.path.insert(0, str(REPO / "etl"))
    from validate.spec import load_cache
    assert load_cache()["Document"].headers == ad.HEADERS


def test_future_date_is_date_invalid():
    assert ad.to_row(meta(**{"Document Date/Time": "12/02/2026 12:01"}), BUCKET, IDENTITY, NOW) == "DATE_INVALID"


def test_future_date_row_goes_to_exceptions_not_the_import_file(tmp_path):
    counts = build(tmp_path, [meta(**{"Document Date/Time": "01/01/2099 00:00"}), meta("102", "2")])
    assert (counts.date_invalid, counts.delivered) == (1, 1)
    assert read_csv(tmp_path / "load" / "documents" / "exceptions.csv")[1:] == [["101", "1", "date_invalid", "DATE_INVALID"]]
    assert len(read_csv(tmp_path / "load" / "documents" / "Documents_0001.csv")) == 2


@pytest.mark.parametrize("value", ["", "03/04/2020", "99/99/2020 10:30", "1820-01-01"])
def test_blank_or_bad_date_is_date_invalid(value):
    assert ad.to_row(meta(**{"Document Date/Time": value}), BUCKET, IDENTITY, NOW) == "DATE_INVALID"


def test_unmapped_category_excluded(tmp_path):
    assert ad.to_row(meta(**{"Document Category": ""}), BUCKET, IDENTITY, NOW) == "CATEGORY_MISSING"
    counts = build(tmp_path, [meta(**{"Document Category": ""})])
    assert counts.category_missing == 1 and counts.delivered == 0


def test_not_verified_goes_to_exceptions(tmp_path):
    counts = build(tmp_path, [meta(), meta("102", "2", KEY_B, SHA_B)], verified={KEY_A: "missing", KEY_B: "mismatch"})
    assert (counts.missing, counts.mismatch, counts.delivered) == (1, 1, 0)
    exc = read_csv(tmp_path / "load" / "documents" / "exceptions.csv")
    assert exc == [list(ad.EXCEPTION_COLUMNS), ["101", "1", "missing", "S3_OBJECT_MISSING"],
                   ["102", "2", "mismatch", "S3_OBJECT_MISMATCH"]]


def test_unknown_verification_counts_as_missing(tmp_path):
    assert build(tmp_path, [meta()], verified={}).missing == 1


def test_same_file_two_documents_two_rows(tmp_path):
    counts = build(tmp_path, [meta("101", "1"), meta("202", "7")])
    rows = read_csv(tmp_path / "load" / "documents" / "Documents_0001.csv")
    assert counts.delivered == 2 and len(rows) == 3
    link = ad.HEADERS.index("Document Link")
    assert rows[1][link] == rows[2][link] == f"s3://{BUCKET}/{KEY_A}"


def test_split_at_max_rows(tmp_path):
    counts = build(tmp_path, [meta(str(100 + i), "1") for i in range(5)], max_rows=2)
    files = sorted(p.name for p in (tmp_path / "load" / "documents").glob("Documents_*.csv"))
    assert files == ["Documents_0001.csv", "Documents_0002.csv", "Documents_0003.csv"] and counts.delivered == 5
    assert [len(read_csv(tmp_path / "load" / "documents" / f)) - 1 for f in files] == [2, 2, 1]
    assert all(read_csv(tmp_path / "load" / "documents" / f)[0] == ad.HEADERS for f in files)


def test_rebuild_removes_files_of_an_earlier_bigger_build(tmp_path):
    build(tmp_path, [meta(str(100 + i), "1") for i in range(5)], max_rows=2)
    build(tmp_path, [meta()], max_rows=2)
    assert sorted(p.name for p in (tmp_path / "load" / "documents").glob("Documents_*.csv")) == ["Documents_0001.csv"]


@pytest.mark.parametrize("identity", ["", "   "])
def test_identity_name_required(tmp_path, identity):
    with pytest.raises(LoadError) as err:
        build(tmp_path, [meta()], identity=identity)
    assert (err.value.code, err.value.file) == ("IDENTITY_NAME_MISSING", "documents")
    assert not (tmp_path / "load").exists()


def test_exceptions_file_has_no_phi_columns(tmp_path):
    build(tmp_path, [meta(status="rejected", reason="UNSUPPORTED_FORMAT"), meta("102", "2", status="excluded"),
                     meta("103", "3", status="failed", reason="FILE_LOCKED")])
    text = (tmp_path / "load" / "documents" / "exceptions.csv").read_text(encoding="utf-8")
    assert text.splitlines()[0] == "src_document_id,src_extref_id,status,reason"
    for phi in ("TESTPATIENT", "01/15/1970", "Scan_", "TEST CLINIC", "DOCTOR"):
        assert phi not in text
    assert read_csv(tmp_path / "load" / "documents" / "exceptions.csv")[1:] == [
        ["101", "1", "rejected", "UNSUPPORTED_FORMAT"], ["102", "2", "excluded", ""], ["103", "3", "failed", "FILE_LOCKED"]]


def test_reconciliation_counts_add_up(tmp_path):
    rows = [meta("1", "1"), meta("2", "1", status="excluded"), meta("3", "1", status="rejected", reason="FILE_MISSING"),
            meta("4", "1", status="failed", reason="UPLOAD_FAILED"), meta("5", "1", KEY_B, SHA_B),
            meta("6", "1", **{"Document Date/Time": ""}), meta("7", "1", **{"Document Category": ""})]
    (tmp_path / "load").mkdir()
    (tmp_path / "load" / "reconciliation.json").write_text(json.dumps({"other": {"rows": 3}}), encoding="utf-8")
    counts = build(tmp_path, rows, verified={KEY_A: "verified", KEY_B: "mismatch"})
    c = counts.as_dict()
    assert c == {"rows": 7, "delivered": 1, "excluded": 1, "rejected": 1, "failed": 1, "missing": 0, "mismatch": 1,
                 "date_invalid": 1, "category_missing": 1, "confidential_hold": 0, "may_error": 0}
    assert c["rows"] == sum(v for k, v in c.items() if k not in ("rows", "may_error"))
    recon = json.loads((tmp_path / "load" / "reconciliation.json").read_text(encoding="utf-8"))
    assert recon["other"] == {"rows": 3} and recon["documents"]["counts"] == c
    assert recon["documents"]["identity_name"] == IDENTITY and recon["documents"]["files"] == ["Documents_0001.csv"]


def test_doc_refs_lists_every_row_with_a_file_in_s3(tmp_path):
    part = write_part(tmp_path / "p.csv.gz", [meta(), meta("2", "1", status="rejected", reason="FILE_MISSING"), _shipped()])
    assert list(ad.doc_refs([part])) == [DocRef(KEY_A, SHA_A, 10), DocRef(KEY_B, SHA_B, 99)]


# ---------- files rejected for athena's limits but shipped to S3: a second index that athena may refuse ----------

def _shipped(doc="3", reason="OVER_PAGE_LIMIT", key=KEY_B, sha=SHA_B, **kw):
    return meta(doc, "1", status="rejected", reason=reason, s3_key=key, sha256=sha, size="99", pages="176", **kw)


def test_a_shipped_reject_goes_to_the_may_error_index_with_its_reason(tmp_path):
    counts = build(tmp_path, [meta(), _shipped()])
    assert (counts.delivered, counts.rejected, counts.may_error) == (1, 1, 1)
    rows = read_csv(tmp_path / "load" / ad.MAY_ERROR_FOLDER / "Documents_0001.csv")
    assert rows[0] == ad.HEADERS and len(rows) == 2
    out = dict(zip(ad.HEADERS, rows[1]))
    assert out["Document Link"] == f"s3://{BUCKET}/{KEY_B}" and out["Identity Name"] == IDENTITY
    assert out["Internal Notes/Description"].startswith("[athena may refuse: OVER_PAGE_LIMIT, 176 pages] Lab Report")
    assert len(read_csv(tmp_path / "load" / ad.FOLDER / "Documents_0001.csv")) == 2          # the main index: meta() only
    assert read_csv(tmp_path / "load" / ad.FOLDER / ad.EXCEPTIONS)[1] == ["3", "1", "rejected", "OVER_PAGE_LIMIT"]


def test_a_reject_without_a_file_or_not_verified_is_not_in_the_may_error_index(tmp_path):
    rows = [meta("2", "1", status="rejected", reason="FILE_MISSING"), _shipped()]
    counts = build(tmp_path, rows, verified={KEY_B: "missing"})
    assert counts.may_error == 0 and not (tmp_path / "load" / ad.MAY_ERROR_FOLDER / "Documents_0001.csv").exists()


def test_reconciliation_lists_the_may_error_files(tmp_path):
    build(tmp_path, [meta(), _shipped()])
    recon = json.loads((tmp_path / "load" / "reconciliation.json").read_text(encoding="utf-8"))
    assert recon["documents"]["may_error_files"] == [f"{ad.MAY_ERROR_FOLDER}/Documents_0001.csv"]


def test_rebuild_removes_stale_may_error_files(tmp_path):
    build(tmp_path, [_shipped(str(n)) for n in range(3)], max_rows=1)
    build(tmp_path, [meta()], max_rows=1)
    assert list((tmp_path / "load" / ad.MAY_ERROR_FOLDER).glob("Documents_*.csv")) == []


def test_part_with_other_columns_is_refused(tmp_path):
    part = tmp_path / "p.csv.gz"
    part.write_bytes(gzip.compress(b"a,b\n1,2\n"))
    with pytest.raises(LoadError) as err:
        ad.build_documents([part], {}, BUCKET, IDENTITY, tmp_path / "load", now=NOW)
    assert err.value.code == "DOCUMENT_PART_COLUMNS_MISSING"


@pytest.fixture
def keep_csv_limit():
    """etl/validate_load.py raises the process-wide csv field limit on import; row_hash tests rely on their own limit."""
    limit = csv.field_size_limit()
    yield
    csv.field_size_limit(limit)


def test_output_passes_validator(tmp_path, monkeypatch, keep_csv_limit):
    sys.path.insert(0, str(REPO / "etl"))
    import validate_load as vl
    monkeypatch.setattr(vl, "XW_DIR", tmp_path / "no-crosswalk")
    build(tmp_path, [meta("101", "1"), meta("102", "2", KEY_B, SHA_B, **{"Document Category": "Admin - Signed Forms & Letters"})])
    rep = vl.validate(tmp_path / "load", now=NOW)
    res = rep.files["documents/Documents_0001.csv"]
    assert res.rows == 2 and res.rows_rejected == 0 and res.headers == [] and not res.issues




# ---------- confidential documents (CONFTYPE <> 0): athena cannot import them as confidential - held out of the index

@pytest.mark.parametrize("conf", ["5", "12"])
def test_a_confidential_document_is_held_out_of_the_index(tmp_path, conf):
    counts = build(tmp_path, [meta(), meta("102", "2", KEY_B, SHA_B, src_confidentiality=conf)])
    assert (counts.delivered, counts.confidential_hold) == (1, 1)
    assert read_csv(tmp_path / "load" / ad.FOLDER / ad.EXCEPTIONS)[1] == ["102", "2", "confidential_hold", "CONFIDENTIAL_HOLD"]


@pytest.mark.parametrize("conf", ["1497990261300710", " 1497990261300710 "])
def test_a_confidential_type_document_is_delivered(tmp_path, conf):           # decision #14 (12/10-12/11): bring them in
    counts = build(tmp_path, [meta(src_confidentiality=conf)])
    assert (counts.delivered, counts.confidential_hold) == (1, 0)


@pytest.mark.parametrize("conf", ["1489691003300680", "1723460078829160"])     # Genetic, Behavioral Health: D1, 12/16
def test_genetic_and_behavioral_health_documents_are_delivered(tmp_path, conf):
    counts = build(tmp_path, [meta(src_confidentiality=conf)])
    assert (counts.delivered, counts.confidential_hold) == (1, 0)


@pytest.mark.parametrize("conf", ["", "0", " "])
def test_a_document_without_confidentiality_is_delivered(tmp_path, conf):
    assert build(tmp_path, [meta(src_confidentiality=conf)]).delivered == 1


def test_a_confidential_reject_is_not_in_the_may_error_index(tmp_path):
    row = meta("3", "1", status="rejected", reason="OVER_PAGE_LIMIT", s3_key=KEY_B, sha256=SHA_B, size="9",
               src_confidentiality="5")
    assert build(tmp_path, [row]).may_error == 0


def test_a_visit_file_gets_the_related_to_label_with_the_pm_appointment_type(tmp_path):
    from oregon_sync.controller.document_labels import AppointmentTypes
    row = meta(src_doc_type="Office Visit", **{"Internal Notes/Description": "Office Visit 03/04/2020 - Follow up",
                                               "Document Category": "Encounter Document - Progress Note"})
    types = AppointmentTypes({("TP-1001", "03/04/2020"): ("Follow Up",)})
    build(tmp_path, [row], appointments=types)
    out = dict(zip(ad.HEADERS, read_csv(tmp_path / "load" / "documents" / "Documents_0001.csv")[1], strict=True))
    assert out["Internal Notes/Description"] == "Related to Office Visit: Follow Up 03/04/2020 - Follow up"


def test_without_an_appointments_file_a_visit_file_still_gets_the_label_without_progress_note(tmp_path):
    row = meta(src_doc_type="Office Visit", **{"Internal Notes/Description": "Office Visit 03/04/2020 - Follow up",
                                               "Document Category": "Encounter Document - Progress Note"})
    build(tmp_path, [row])
    out = dict(zip(ad.HEADERS, read_csv(tmp_path / "load" / "documents" / "Documents_0001.csv")[1], strict=True))
    assert out["Internal Notes/Description"] == "Related to Office Visit: 03/04/2020 - Follow up"


def test_the_reconciliation_says_whether_pm_appointment_types_were_used(tmp_path):
    from oregon_sync.controller.document_labels import AppointmentTypes
    build(tmp_path, [meta()], appointments=AppointmentTypes({}))
    data = json.loads((tmp_path / "load" / "reconciliation.json").read_text(encoding="utf-8"))
    assert data["documents"]["pm_appointment_types"] is True


# ---------- extract_note_text parts (agent 3.4.0+): one line per note part; athena gets the note's encounter PDF

NOTE_COLUMNS = [c for c in PART_COLUMNS if c not in ("Middle Name", "src_extref_id", "src_file_extension")] + [
    "src_part_document_id", "src_note_format", "src_note_chunks", "pdf_status", "pdf_reason", "pdf_missing", "pdf_s3_key",
    "pdf_sha256"]       # as the agent writes them: no Middle Name, no src_extref_id, no PDF size
KEY_NOTE = "migration/Oregon/sync/documents/TP-1001/101_note.rtf"
KEY_PDF = "migration/Oregon/sync/documents/TP-1001/101_encounter.pdf"
KEY_XML = "migration/Oregon/sync/documents/TP-1001/102_note.xml"


def note(doc="101", part=None, fmt="rtf", pdf_status="uploaded", pdf_reason="", status="uploaded", reason="",
         **overrides) -> dict[str, str]:
    row = {c: v for c, v in meta(doc=doc, key=KEY_NOTE, status=status, reason=reason).items() if c in NOTE_COLUMNS}
    row.update({"src_part_document_id": part or doc, "src_note_format": fmt, "src_note_chunks": "1",
                "pdf_status": pdf_status, "pdf_reason": pdf_reason,
                "pdf_s3_key": KEY_PDF if pdf_status in ("uploaded", "rejected") else "",
                "pdf_sha256": SHA_B if pdf_status in ("uploaded", "rejected") else ""})
    row.update(overrides)
    return row


def write_note_part(path: Path, rows: list[dict[str, str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, NOTE_COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    return path


def build_notes(tmp_path, rows, verified=None):
    part = write_note_part(tmp_path / "parts" / "b0001" / "documents.csv.gz", rows)
    verified = verified if verified is not None else {KEY_PDF: "verified", KEY_XML: "verified", KEY_NOTE: "verified"}
    return ad.build_documents([part], verified, BUCKET, IDENTITY, tmp_path / "load", now=NOW)


def delivered_links(tmp_path) -> list[str]:
    rows = read_csv(tmp_path / "load" / "documents" / "Documents_0001.csv")
    return [dict(zip(rows[0], r))["Document Link"] for r in rows[1:]]


def exception_rows(tmp_path) -> list[list[str]]:
    return read_csv(tmp_path / "load" / "documents" / "exceptions.csv")[1:]


def test_a_typed_note_is_delivered_as_its_encounter_pdf_not_its_rtf(tmp_path):
    counts = build_notes(tmp_path, [note()])
    assert (counts.rows, counts.delivered) == (1, 1)
    assert delivered_links(tmp_path) == [f"s3://{BUCKET}/{KEY_PDF}"]


def test_note_part_reads_without_middle_name_or_extref_columns(tmp_path):
    rows = list(ad.read_parts([write_note_part(tmp_path / "b" / "documents.csv.gz", [note()])]))
    assert rows[0]["Middle Name"] == "" and rows[0]["src_extref_id"] == ""


def test_a_signed_addendum_is_excluded_it_is_printed_inside_the_note_pdf(tmp_path):
    counts = build_notes(tmp_path, [note(), note(part="201")])
    assert (counts.rows, counts.delivered, counts.excluded) == (2, 1, 1)
    assert exception_rows(tmp_path) == [["101", "201", "excluded", "NOTE_ADDENDUM_IN_PDF"]]


def test_a_note_that_only_points_to_an_attached_file_is_excluded(tmp_path):
    counts = build_notes(tmp_path, [note(pdf_status="attached_file")])
    assert (counts.delivered, counts.excluded) == (0, 1)
    assert exception_rows(tmp_path) == [["101", "", "excluded", "NOTE_ATTACHED_FILE"]]


def test_a_note_without_a_pdf_run_is_excluded_not_delivered_as_rtf(tmp_path):
    counts = build_notes(tmp_path, [note(pdf_status="")])
    assert (counts.delivered, counts.excluded) == (0, 1)
    assert exception_rows(tmp_path) == [["101", "", "excluded", "NOTE_PDF_NOT_BUILT"]]


def test_an_xml_note_is_delivered_as_its_pdf_not_as_xml(tmp_path):
    counts = build_notes(tmp_path, [note(doc="102", fmt="xml", s3_key=KEY_XML)])      # athena takes no XML (12/30)
    assert counts.delivered == 1 and delivered_links(tmp_path) == [f"s3://{BUCKET}/{KEY_PDF}"]


def test_an_xml_note_of_an_older_run_without_its_pdf_is_excluded(tmp_path):
    row = note(doc="102", fmt="xml", pdf_status="not_built", pdf_reason="NOTE_DOCDATA2", s3_key=KEY_XML)
    counts = build_notes(tmp_path, [row])
    assert (counts.delivered, counts.excluded) == (0, 1)
    assert exception_rows(tmp_path) == [["102", "", "excluded", "NOTE_PDF_NOT_BUILT"]]


def test_a_failed_pdf_is_failed_with_the_pdf_reason(tmp_path):
    counts = build_notes(tmp_path, [note(pdf_status="failed", pdf_reason="PDF_RENDER_FAILED")])
    assert (counts.delivered, counts.failed) == (0, 1)
    assert exception_rows(tmp_path) == [["101", "", "failed", "PDF_RENDER_FAILED"]]


def test_an_over_limit_pdf_is_rejected_and_goes_to_may_error(tmp_path):
    counts = build_notes(tmp_path, [note(pdf_status="rejected", pdf_reason="OVER_PAGE_LIMIT")])
    assert (counts.delivered, counts.rejected, counts.may_error) == (0, 1, 1)
    rows = read_csv(tmp_path / "load" / "documents_may_error" / "Documents_0001.csv")
    assert dict(zip(rows[0], rows[1]))["Document Link"] == f"s3://{BUCKET}/{KEY_PDF}"


def test_an_empty_note_stays_excluded_with_its_reason(tmp_path):
    counts = build_notes(tmp_path, [note(status="excluded", reason="NOTE_EMPTY", pdf_status="")])
    assert counts.excluded == 1 and exception_rows(tmp_path) == [["101", "", "excluded", "NOTE_EMPTY"]]


def test_an_unverified_pdf_is_not_delivered(tmp_path):
    counts = build_notes(tmp_path, [note()], verified={})
    assert (counts.delivered, counts.missing) == (0, 1)


def test_doc_refs_of_a_note_part_are_the_pdfs_with_unknown_size(tmp_path):
    part = write_note_part(tmp_path / "b" / "documents.csv.gz", [note(), note(part="201"), note(pdf_status="attached_file")])
    assert list(ad.doc_refs([part])) == [DocRef(KEY_PDF, SHA_B, None)]


# ---------- #39 (ONA 12/30): the Outlook .msg / web page .html files held in PM are not needed

@pytest.mark.parametrize("ext", [".msg", ".html", ".htm"])
def test_pm_email_and_web_page_files_are_left_out_not_may_error(tmp_path, ext):
    row = meta(status="rejected", reason="UNSUPPORTED_FORMAT", key=KEY_B, sha=SHA_B, src_doc_type="PM file",
               src_file_extension=ext, s3_key=KEY_B, sha256=SHA_B, size="10")
    counts = build(tmp_path, [row])
    assert (counts.excluded, counts.rejected, counts.may_error) == (1, 0, 0)
    assert read_csv(tmp_path / "load" / "documents" / "exceptions.csv")[1][2:] == ["excluded", "ONA_NOT_NEEDED_PM_FILE"]


def test_an_ehr_html_file_is_not_touched_by_the_pm_rule(tmp_path):
    row = meta(status="rejected", reason="UNSUPPORTED_FORMAT", key=KEY_B, sha=SHA_B, src_doc_type="External Other",
               src_file_extension=".html", s3_key=KEY_B, sha256=SHA_B, size="10")
    counts = build(tmp_path, [row])
    assert (counts.rejected, counts.may_error) == (1, 1)


def test_a_pm_tif_file_still_moves(tmp_path):
    counts = build(tmp_path, [meta(src_doc_type="PM file", src_file_extension=".tif")])
    assert counts.delivered == 1
