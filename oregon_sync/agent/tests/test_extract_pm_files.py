"""Unit tests for the extract_pm_files handler (client mapping sheet #8, 12/04: move the files held in the PM database, AS
THEY ARE): each file of a batch of PM patients uploaded to <patient id>/PM<attachment id>_<file name>, one metadata part per
batch in the athena Documents part layout (documents_tool verify / build / rejects reuse it), problem files reported.
The PM source is a fake with synthetic files (TESTPATIENT); the uploader is a fake.
   py -m pytest oregon_sync/agent/tests/test_extract_pm_files.py -q"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
from datetime import datetime, time
from pathlib import Path

from pypdf import PdfWriter

from oregon_sync.agent import handlers as h
from oregon_sync.agent.sources.pm import PmFile, PmSourceError
from oregon_sync.agent.tests.test_handlers import FakeUploader
from oregon_sync.common import keys
from oregon_sync.common.protocol import Command, decode_result, encode
from oregon_sync.controller import athena_documents

CLIENT, RUN = "acme", "run1"
IN_WINDOW, OUT_OF_WINDOW = datetime(2026, 12, 2, 20, 0), datetime(2026, 12, 2, 12, 0)
PHI = ("TESTPATIENT", "01/15/1970", "Scan_TESTPATIENT")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _pdf(pages: int = 1) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _file(aid: int, name: str, data: bytes | None, included: bool = True, created: str = "03/04/2015 09:05",
          ftype: str = "") -> PmFile:
    size = len(data) if data is not None else 0
    return PmFile(aid, "TP-1001", "TESTPATIENT", "Jo", "", "F", "01/15/1970", name, ftype, created, size, included)


class FakePmFiles:
    def __init__(self, files: list[tuple[PmFile, bytes | None]], error: Exception | None = None):
        self.files, self.error, self.calls = files, error, []

    def iter_files(self, patient_ids, max_bytes):
        self.calls.append((tuple(patient_ids), max_bytes))
        if self.error:
            raise self.error
        for f, data in self.files:
            yield f, (None if data is None or len(data) == 0 or len(data) > max_bytes else data)


def _ctx(tmp_path: Path, pm, uploader=None, now=IN_WINDOW):
    return h.AgentContext(client=CLIENT, pm=pm, ehr=None, attachments_root=None, manifest_file=None,
                          uploader=uploader or FakeUploader(), work_dir=tmp_path / "work", window=(time(19), time(6)),
                          now=lambda: now)


def _run(ctx, **params):
    params = {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], **params}
    result = h.REGISTRY["extract_pm_files"](Command("c1", RUN, "extract_pm_files", params, "2026-12-02T00:00:00Z"), ctx)
    body = encode(result)
    assert not [p for p in PHI if p in body]
    assert decode_result(body) == result
    return result


def _part(uploader) -> list[dict]:
    data = uploader.files[keys.part_key(CLIENT, RUN, "b1", "pm_files", "documents.csv.gz")]
    return list(csv.DictReader(io.StringIO(gzip.decompress(data).decode("utf-8"))))


def _key(aid: int, name: str) -> str:
    return keys.patient_document_key(CLIENT, "TP-1001", f"PM{aid}", name)


def test_copies_each_file_as_it_is_and_reports_problem_files(tmp_path):
    pdf = _pdf(2)
    pm = FakePmFiles([(_file(11, "Scan_TESTPATIENT.pdf", pdf), pdf), (_file(12, "photo.png", PNG), PNG),
                      (_file(13, "mail.msg", b"MSG"), b"MSG"), (_file(14, "empty.tif", b""), b""),
                      (_file(15, "old.pdf", pdf, included=False), pdf)])
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, pm, uploader))
    part_key = keys.part_key(CLIENT, RUN, "b1", "pm_files", "documents.csv.gz")
    assert uploader.uploaded_keys() == [_key(11, "Scan_TESTPATIENT.pdf"), _key(12, "photo.png"), _key(13, "mail.msg"),
                                        part_key]                    # .msg: athena refuses it - shipped and reported
    assert uploader.files[_key(11, "Scan_TESTPATIENT.pdf")] == pdf
    assert result.counts == {"rows": 5, "uploaded": 2, "excluded": 1, "rejected": 2, "failed": 0}
    assert result.status == "partial" and [a.s3_key for a in result.artifacts] == [part_key]
    assert sorted((i.ref, i.status, i.reason) for i in result.items) == [
        ("PM13", "rejected", "UNSUPPORTED_FORMAT"), ("PM14", "rejected", "FILE_EMPTY")]
    part = _part(uploader)
    assert set(athena_documents.PART_REQUIRED) <= set(part[0])          # the documents_tool build reads it as it is
    first = part[0]
    assert (first["src_document_id"], first["Client Record Number 1"], first["Record Number Category 1"]) == \
        ("PM11", "TP-1001", "Legacy Patient ID")
    assert (first["Document Date/Time"], first["Document Category"], first["Internal Notes/Description"]) == \
        ("03/04/2015 09:05", h.PM_FILE_CATEGORY, "PM file - Scan_TESTPATIENT.pdf")
    assert (first["status"], first["sha256"], first["size"], first["pages"]) == \
        ("uploaded", hashlib.sha256(pdf).hexdigest(), str(len(pdf)), "2")
    assert [(r["src_document_id"], r["status"], r["reason"]) for r in part] == [
        ("PM11", "uploaded", ""), ("PM12", "uploaded", ""), ("PM13", "rejected", "UNSUPPORTED_FORMAT"),
        ("PM14", "rejected", "FILE_EMPTY"), ("PM15", "excluded", "")]
    assert part[4]["include_flag"] == "N" and part[4]["exclude_reason"] == "obsolete PM chart"
    assert not (tmp_path / "work" / "c1").exists()


def test_a_file_larger_than_the_ship_limit_is_not_read_or_copied(tmp_path, monkeypatch):
    monkeypatch.setattr(h.document_files, "SHIP_MAX_BYTES", 10)
    pm = FakePmFiles([(_file(21, "huge.pdf", b"x" * 50), b"x" * 50)])
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, pm, uploader))
    assert pm.calls[0][1] == 10 and [(i.ref, i.reason) for i in result.items] == [("PM21", "OVER_SIZE_LIMIT")]
    assert uploader.uploaded_keys() == [keys.part_key(CLIENT, RUN, "b1", "pm_files", "documents.csv.gz")]


def test_a_file_shorter_than_its_database_size_is_failed_not_uploaded(tmp_path):
    f = _file(31, "cut.pdf", _pdf())
    pm = FakePmFiles([(PmFile(*[getattr(f, n) for n in PmFile.__dataclass_fields__][:10], f.bytes + 5, True), _pdf())])
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, pm, uploader))
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("PM31", "failed", "SIZE_MISMATCH")]
    assert len(uploader.uploaded_keys()) == 1                              # the part only


def test_outside_the_window_and_bad_ids_are_refused(tmp_path):
    pm = FakePmFiles([])
    assert _run(_ctx(tmp_path, pm, now=OUT_OF_WINDOW)).error_code == "OUTSIDE_WINDOW"
    assert _run(_ctx(tmp_path, pm), pm_patient_ids=["bad id; drop"]).error_code == "BAD_PARAMS"
    assert pm.calls == []


def test_a_pm_fault_fails_the_command_with_a_code_only(tmp_path):
    pm = FakePmFiles([], error=PmSourceError("PM_FILES_FAILED", "PatientProfileAttachment", "OperationalError"))
    result = _run(_ctx(tmp_path, pm))
    assert result.status == "failed" and result.error_code == "QUERY_FAILED"


def test_the_pm_type_column_gives_the_file_extension_when_the_name_has_none():
    # PM keeps the file type in Type (tif / jpg / pdf) and the Name without an extension (PM report P2A, 12/04)
    assert h.pm_file_name(_file(1, "Scan 2015", b"x", ftype="tif")) == "Scan 2015.tif"
    assert h.pm_file_name(_file(1, "report.PDF", b"x", ftype="pdf")) == "report.PDF"      # already there: kept
    assert h.pm_file_name(_file(1, "visit 12.22", b"x", ftype="TIF")) == "visit 12.22.tif"
    assert h.pm_file_name(_file(1, "photo.png", b"x", ftype="")) == "photo.png"            # no type: the name as it is
    assert h.pm_file_name(_file(1, "", b"x", ftype="jpg")) == "PM1.jpg"                    # no name: the attachment id


def test_an_extensionless_pm_tif_is_checked_and_stored_as_a_tif(tmp_path):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("1", (8, 8)).save(buf, format="TIFF")
    tif = buf.getvalue()
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, FakePmFiles([(_file(41, "Scan_TESTPATIENT", tif, ftype="tif"), tif)]), uploader))
    assert result.counts["uploaded"] == 1 and not result.items
    assert uploader.uploaded_keys()[0] == _key(41, "Scan_TESTPATIENT.tif")
    row = _part(uploader)[0]
    assert (row["src_file_extension"], row["pages"], row["Internal Notes/Description"]) ==         (".tif", "1", "PM file - Scan_TESTPATIENT.tif")


def _tif(frames: int = 1) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    first, *rest = [Image.new("1", (8, 8)) for _ in range(frames)]
    first.save(buf, format="TIFF", save_all=True, append_images=rest)
    return buf.getvalue()


def test_a_gzip_stored_pm_file_is_unzipped_checked_and_uploaded_as_the_original(tmp_path):
    tif = _tif(frames=2)
    stored = gzip.compress(tif)
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, FakePmFiles([(_file(42, "Scan_TESTPATIENT", stored, ftype="tif"), stored)]), uploader))
    assert result.counts["uploaded"] == 1 and not result.items
    assert uploader.files[_key(42, "Scan_TESTPATIENT.tif")] == tif
    row = _part(uploader)[0]
    assert (row["status"], row["pages"], row["size"]) == ("uploaded", "2", str(len(tif)))
    assert row["sha256"] == hashlib.sha256(tif).hexdigest()


def test_a_gzip_pm_file_that_unzips_past_the_ship_limit_is_rejected_unread(tmp_path, monkeypatch):
    from oregon_sync.agent.sources import document_files
    stored = gzip.compress(b"\x00" * 4096)
    monkeypatch.setattr(document_files, "SHIP_MAX_BYTES", 1024)
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, FakePmFiles([(_file(43, "Big_TESTPATIENT", stored, ftype="tif"), stored)]), uploader))
    assert _key(43, "Big_TESTPATIENT.tif") not in uploader.files
    assert [(i.status, i.reason) for i in result.items] == [("rejected", "OVER_SIZE_LIMIT")]


def test_a_broken_gzip_pm_file_fails_and_is_not_uploaded(tmp_path):
    stored = gzip.compress(_tif())[:-12]                         # cut short: no end of stream
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, FakePmFiles([(_file(44, "Cut_TESTPATIENT", stored, ftype="tif"), stored)]), uploader))
    assert _key(44, "Cut_TESTPATIENT.tif") not in uploader.files
    assert [(i.status, i.reason) for i in result.items] == [("failed", "FILE_UNZIP_FAILED")]
