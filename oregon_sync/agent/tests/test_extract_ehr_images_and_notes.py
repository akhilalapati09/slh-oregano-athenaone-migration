"""Unit tests for agent 2.7.0: extract_ehr_images (images stored inside athenaFlow, ML.DOCIMAGES - ONA IT #7, user 12/08: move
them to the patient's S3 folder AS THEY ARE) and extract_note_text (the note text of chosen documents, for the confidential
samples - user 12/08). The EHR source is a fake with synthetic rows and bytes (TESTPATIENT); the uploader is a fake.
   py -m pytest oregon_sync/agent/tests/test_extract_ehr_images_and_notes.py -q"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from contextlib import contextmanager
from datetime import datetime, time
from pathlib import Path

import pytest

from oregon_sync.agent import handlers as h
from oregon_sync.agent.sources import document_files
from oregon_sync.agent.sources.ehr import EhrSourceError
from oregon_sync.agent.tests.test_handlers import FakePm, FakeUploader
from oregon_sync.common import keys
from oregon_sync.common.protocol import Command, decode_result, encode

CLIENT, RUN = "acme", "run1"
IN_WINDOW, OUT_OF_WINDOW = datetime(2026, 12, 2, 20, 0), datetime(2026, 12, 2, 12, 0)
PHI = ("TESTPATIENT", "01/15/1970", "Knee photo TESTPATIENT", "Patient reports TESTPATIENT")
USERS = ("1000000000000001",)
BASE = ["Record Number Category 1", "Client Record Number 1", "Last Name", "First Name", "Middle Name", "DOB", "Legal Sex",
        "Department", "Document Date/Time", "Document Category", "Document Label", "Internal Notes/Description", "Notes",
        "src_ehr_mrn", "src_document_id"]
S12 = BASE + ["src_extref_id", "src_master_document_id", "src_reference_type", "src_file_ref", "src_file_extension",
              "src_doc_type", "src_status", "practice_owned", "include_flag", "exclude_reason", "src_owner_pvid",
              "src_signer_pvid", "src_confidentiality", "src_parent_document_id", "src_image_id", "src_image_bytes",
              "src_image_title"]
S09 = BASE + ["src_doc_type", "src_category", "src_status", "src_owner_pvid", "src_signer_pvid", "src_confidentiality",
              "src_visible_doc_id", "practice_owned", "include_flag", "exclude_reason", "src_location_id", "src_signed_by"]
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
ODD = b"GEIMG\x00\x01" + b"\x00" * 24          # not a format we know: shipped as .bin, rejected UNSUPPORTED_FORMAT


class FakeEhr:
    """Writes S12 / S09 rows as the runner would and serves image bytes and note chunks."""

    def __init__(self, s12=(), s09=(), images=None, notes=None, user_pvids=USERS, prints=None, data2=None):
        self.s12, self.s09, self.user_pvids = list(s12), list(s09), tuple(user_pvids)
        self.images, self.notes, self.prints = dict(images or {}), dict(notes or {}), dict(prints or {})
        self.data2 = dict(data2 or {})
        self.calls: list[str] = []

    @contextmanager
    def limits(self, call_timeout_ms: int, max_attempts: int, total_s: float):
        yield self

    def extract(self, pm_patient_ids, out_dir: Path, segments=()) -> dict[str, int]:
        self.calls.append(f"extract:{','.join(segments)}")
        out_dir.mkdir(parents=True)
        name, cols, rows = (("EHR_S12_embedded_images", S12, self.s12) if segments == ["S12"]
                            else ("EHR_S09_documents_index", S09, self.s09))
        with gzip.open(out_dir / f"{name}.csv.gz", "wt", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, cols)
            w.writeheader()
            w.writerows({c: r.get(c, "") for c in cols} for r in rows)
        return {name: len(rows)}

    def image(self, image_id: str, document_id: str, max_bytes: int) -> bytes | None:
        self.calls.append(f"image:{image_id}")
        return self.images.get(image_id)

    def locations(self) -> dict:
        return {}

    def note_text(self, document_id: str) -> list[tuple[str, str, str]]:
        self.calls.append(f"note:{document_id}")
        return self.notes.get(document_id, [])

    def note_data2(self, document_id: str, max_bytes: int) -> list[bytes]:
        self.calls.append(f"data2:{document_id}")
        value = self.data2.get(document_id, [])
        if isinstance(value, Exception):
            raise value
        return value

    def note_print(self, document_id: str) -> dict:
        self.calls.append(f"print:{document_id}")
        value = self.prints.get(document_id, {"home_phone": "", "provider": {}, "signatures": [], "header": {}, "filed": []})
        if isinstance(value, Exception):
            raise value
        return value


def _img(doc: str, pic: str, size: int, include: str = "Y", title: str = "Knee photo TESTPATIENT") -> dict:
    return {"Record Number Category 1": "Legacy Patient ID", "Client Record Number 1": "TP-1001", "Last Name": "TESTPATIENT",
            "DOB": "01/15/1970", "Document Date/Time": "03/04/2020 10:30", "Document Category": "Encounter Document",
            "Internal Notes/Description": "Office Visit 03/04/2020", "src_document_id": doc, "src_extref_id": pic,
            "src_file_ref": f"DOCIMAGES:{pic}", "include_flag": include, "src_image_id": pic,
            "src_image_bytes": str(size), "src_image_title": title, "src_confidentiality": "0",
            "exclude_reason": "" if include == "Y" else "document not owned or signed by a practice user"}


def _doc(doc: str, owned: str = "OWNER", status: str = "S", conf: str = "3") -> dict:
    return {"Record Number Category 1": "Legacy Patient ID", "Client Record Number 1": "TP-1001", "Last Name": "TESTPATIENT",
            "DOB": "01/15/1970", "Document Date/Time": "05/06/2021 08:00", "src_document_id": doc,
            "src_doc_type": "Diagnostic Report Other", "src_status": status, "practice_owned": owned,
            "src_confidentiality": conf, "include_flag": "Y"}


def _ctx(tmp_path: Path, ehr, uploader=None, now=IN_WINDOW):
    return h.AgentContext(client=CLIENT, pm=FakePm(), ehr=ehr, attachments_root=None, manifest_file=None,
                          uploader=uploader or FakeUploader(), work_dir=tmp_path / "work", window=(time(19), time(6)),
                          now=lambda: now)


def _run(ctx, kind: str, **params):
    params = {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], **params}
    result = h.REGISTRY[kind](Command("c1", RUN, kind, params, "2026-12-02T00:00:00Z"), ctx)
    body = encode(result)
    assert not [p for p in PHI if p in body]
    assert decode_result(body) == result
    return result


def _part(uploader: FakeUploader, source: str) -> list[dict]:
    data = uploader.files[keys.part_key(CLIENT, RUN, "b1", source, "documents.csv.gz")]
    return list(csv.DictReader(io.StringIO(gzip.decompress(data).decode("utf-8"))))


# ---------- image format from the first bytes ----------

@pytest.mark.parametrize("data, ext", [
    (PNG, "png"), (JPG, "jpg"), (b"BM" + b"\x00" * 30, "bmp"), (b"GIF89a" + b"\x00" * 10, "gif"),
    (b"II*\x00" + b"\x00" * 10, "tif"), (b"MM\x00*" + b"\x00" * 10, "tif"), (b"%PDF-1.4\n", "pdf"), (ODD, None), (b"", None)])
def test_image_extension_from_first_bytes(data, ext):
    assert document_files.image_extension(data) == ext


# ---------- extract_ehr_images ----------

def test_images_uploaded_as_they_are_to_the_patient_folder(tmp_path):
    ehr = FakeEhr(s12=[_img("201", "9001", len(PNG)), _img("201", "9002", len(JPG)), _img("202", "9003", len(PNG), "N")],
                  images={"9001": PNG, "9002": JPG, "9003": PNG})
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_ehr_images")
    png_key = keys.patient_document_key(CLIENT, "TP-1001", "201", "image_9001.png")
    assert png_key == f"{CLIENT}/sync/documents/TP-1001/201_image_9001.png"
    assert uploader.files[png_key] == PNG
    assert ehr.calls == ["extract:S12", "image:9001", "image:9002"]                   # 9003: out of scope, never read
    assert result.counts == {"rows": 3, "uploaded": 2, "excluded": 1, "rejected": 0, "failed": 0}
    assert result.status == "ok"
    part = _part(uploader, "ehr_images")
    assert [r["status"] for r in part] == ["uploaded", "uploaded", "excluded"]
    assert [r["src_file_extension"] for r in part] == ["png", "jpg", ""]
    assert part[0]["sha256"] == hashlib.sha256(PNG).hexdigest() and part[0]["s3_key"] == png_key
    assert part[0]["Internal Notes/Description"] == "Image in Office Visit 03/04/2020"
    assert part[0]["pages"] == "1"


def test_unknown_image_format_is_shipped_as_bin_and_rejected(tmp_path):
    ehr, uploader = FakeEhr(s12=[_img("201", "9001", len(ODD))], images={"9001": ODD}), FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_ehr_images")
    key = keys.patient_document_key(CLIENT, "TP-1001", "201", "image_9001.bin")
    assert uploader.files[key] == ODD
    assert result.counts["rejected"] == 1 and result.items[0].reason == "UNSUPPORTED_FORMAT"
    assert result.items[0].ref == "201:9001"
    assert _part(uploader, "ehr_images")[0]["src_file_extension"] == "bin"


def test_image_size_mismatch_fails_and_is_not_uploaded(tmp_path):
    ehr, uploader = FakeEhr(s12=[_img("201", "9001", len(PNG) + 5)], images={"9001": PNG}), FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_ehr_images")
    assert result.counts["failed"] == 1 and result.items[0].reason == "SIZE_MISMATCH"
    assert uploader.uploaded_keys() == [keys.part_key(CLIENT, RUN, "b1", "ehr_images", "documents.csv.gz")]


def test_stored_image_larger_than_its_recorded_size_fails_the_row_only(tmp_path):
    class Bigger(FakeEhr):
        def image(self, image_id, document_id, max_bytes):
            raise ValueError("blob larger than max_bytes")
    ehr = Bigger(s12=[_img("201", "9001", 10), _img("201", "9002", len(PNG))])
    result = _run(_ctx(tmp_path, ehr), "extract_ehr_images")
    assert result.counts["failed"] == 2 and {i.reason for i in result.items} == {"SIZE_MISMATCH"}


def test_empty_and_oversized_images_are_rejected_without_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(document_files, "SHIP_MAX_BYTES", 10)
    ehr = FakeEhr(s12=[_img("201", "9001", 0), _img("201", "9002", 11)], images={"9001": b"", "9002": PNG})
    result = _run(_ctx(tmp_path, ehr), "extract_ehr_images")
    assert [i.reason for i in result.items] == ["FILE_EMPTY", "OVER_SIZE_LIMIT"]
    assert ehr.calls == ["extract:S12"]


def test_images_need_the_user_list_and_the_window(tmp_path):
    for ehr, now, code in ((FakeEhr(user_pvids=()), IN_WINDOW, "USER_LIST_MISSING"), (FakeEhr(), OUT_OF_WINDOW, "OUTSIDE_WINDOW")):
        result = _run(_ctx(tmp_path / code, ehr, now=now), "extract_ehr_images")
        assert result.status == "failed" and result.error_code == code and ehr.calls == []


# ---------- extract_note_text ----------

RTF = "{\\rtf1\\ansi Patient reports TESTPATIENT headache.}"


def test_note_text_of_in_scope_documents_uploaded_as_stored(tmp_path):
    notes = {"301": [("0", "301", RTF[:20]), ("0", "301", RTF[20:]), ("1", "305", "Addendum text")],
             "302": [("0", "302", "Plain text note")]}
    ehr = FakeEhr(s09=[_doc("301"), _doc("302", owned="BOTH"), _doc("303", owned="N")], notes=notes)
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=["301", "302", "303", "399"])
    rtf_key = keys.patient_document_key(CLIENT, "TP-1001", "301", "note.rtf")
    add_key = keys.patient_document_key(CLIENT, "TP-1001", "301", "note.txt", attachment_id="305")
    txt_key = keys.patient_document_key(CLIENT, "TP-1001", "302", "note.txt")
    assert uploader.files[rtf_key].decode("utf-8") == RTF                                  # chunks joined, nothing added
    assert uploader.files[add_key].decode("utf-8") == "Addendum text"
    assert uploader.files[txt_key].decode("utf-8") == "Plain text note"
    assert ehr.calls == ["extract:S09", "note:301", "print:301", "note:302", "print:302"]  # 303 other, 399 not found
    assert result.counts == {"rows": 3, "uploaded": 3, "excluded": 2, "rejected": 0, "failed": 0, "print_failed": 0}
    assert sorted((i.ref, i.reason) for i in result.items) == [("303", "NOT_IN_SCOPE"), ("399", "NOT_IN_SCOPE")]
    part = _part(uploader, "note_text")
    assert [(r["src_document_id"], r["src_part_document_id"], r["src_note_format"]) for r in part] == [
        ("301", "301", "rtf"), ("301", "305", "txt"), ("302", "302", "txt")]
    assert part[0]["src_doc_type"] == "Diagnostic Report Other" and part[0]["src_confidentiality"] == "3"


def test_note_without_text_is_rejected(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], notes={"301": [("0", "301", "   ")]})
    result = _run(_ctx(tmp_path, ehr), "extract_note_text", document_ids=["301"])
    assert result.counts["rejected"] == 1 and result.items[0].reason == "NOTE_EMPTY"
    assert ehr.calls == ["extract:S09", "note:301", "data2:301"]           # DOCDATA2 looked at before giving up (3.8.3)


# ---------- notes whose content is in ML.DOCDATA2 (3.8.3, Q40: 6,267 text/xml documents) ----------

XML = [b"<?xml version=\"1.0\"?><Report><Line>TESTPATIENT result ", b"normal</Line></Report>"]


def test_note_in_docdata2_uploaded_as_stored(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], data2={"301": XML})
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=["301"])
    assert uploader.files[keys.patient_document_key(CLIENT, "TP-1001", "301", "note.xml")] == b"".join(XML)
    assert ehr.calls == ["extract:S09", "note:301", "data2:301", "print:301"]
    (row,) = _part(uploader, "note_text")
    assert (row["src_part_document_id"], row["src_note_format"], row["src_note_chunks"]) == ("301", "xml", "2")
    assert result.status == "ok" and result.counts["uploaded"] == 1


def test_docdata2_text_that_is_not_xml_is_a_txt_file(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], data2={"301": [b"Plain report text"]})
    uploader = FakeUploader()
    _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=["301"])
    assert uploader.files[keys.patient_document_key(CLIENT, "TP-1001", "301", "note.txt")] == b"Plain report text"


def test_blank_docdata2_is_still_an_empty_note(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], data2={"301": [b"  \r\n"]})
    result = _run(_ctx(tmp_path, ehr), "extract_note_text", document_ids=["301"])
    assert result.items[0].reason == "NOTE_EMPTY" and "print:301" not in ehr.calls


def test_docdata2_over_the_size_limit_is_rejected_unread(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], data2={"301": ValueError("blob larger than max_bytes")})
    result = _run(_ctx(tmp_path, ehr), "extract_note_text", document_ids=["301"])
    assert result.counts["rejected"] == 1 and result.items[0].reason == "OVER_SIZE_LIMIT"


def test_typed_text_wins_over_docdata2(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], notes={"301": [("0", "301", "Typed")]}, data2={"301": XML})
    _run(_ctx(tmp_path, ehr), "extract_note_text", document_ids=["301"])
    assert "data2:301" not in ehr.calls


@pytest.mark.parametrize("ids", [[], ["12a"], ["1"] * 201])
def test_note_text_refuses_bad_document_lists(tmp_path, ids):
    result = _run(_ctx(tmp_path, FakeEhr()), "extract_note_text", document_ids=ids)
    assert result.status == "failed" and result.error_code == "BAD_PARAMS"


def test_unsigned_document_is_not_read(tmp_path):
    ehr = FakeEhr(s09=[_doc("301", status="U")], notes={"301": [("0", "301", "x")]})
    result = _run(_ctx(tmp_path, ehr), "extract_note_text", document_ids=["301"])
    assert ehr.calls == ["extract:S09"] and result.items[0].reason == "NOT_IN_SCOPE"


PRINT = {"home_phone": "(555)010-0001", "provider": {"first": "Testa", "middle": "N", "last": "Provider", "suffix": "MD"},
         "signatures": [{"part": "301", "time": "06/08/2017 15:52:10", "action": "final", "first": "Testa", "middle": "N",
                         "last": "Provider", "suffix": "MD"}],
         "header": {"middle": "Q", "work_phone": "(555)010-0002", "insurance": {"name": "Medicare", "plan": "10", "group": ""}},
         "filed": [{"time": "06/08/2017 16:00:00", "note": "Attachment: scan"}]}


def test_note_print_fields_ride_on_every_part_row_of_the_note(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], notes={"301": [("0", "301", RTF), ("1", "305", "Addendum")]}, prints={"301": PRINT})
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=["301"])
    part = _part(uploader, "note_text")
    assert [r["print_home_phone"] for r in part] == ["(555)010-0001"] * 2
    assert all(json.loads(r["print_provider"]) == PRINT["provider"] for r in part)
    assert all(json.loads(r["print_signatures"]) == PRINT["signatures"] for r in part)
    assert all(json.loads(r["print_header"]) == PRINT["header"] for r in part)
    assert all(json.loads(r["print_filed"]) == PRINT["filed"] for r in part)
    assert result.status == "ok" and result.counts["uploaded"] == 2


def test_note_print_failure_keeps_the_note_and_flags_it(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], notes={"301": [("0", "301", RTF)]},
                  prints={"301": EhrSourceError("EHR_NOTE_PRINT_READ_FAILED", "S10")})
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=["301"])
    part = _part(uploader, "note_text")
    assert result.counts["uploaded"] == 1 and result.counts["print_failed"] == 1
    assert [(i.ref, i.reason) for i in result.items] == [("301:print", "NOTE_PRINT_FAILED")]
    assert part[0]["print_home_phone"] == "" and part[0]["print_signatures"] == ""
    assert part[0]["print_header"] == "" and part[0]["print_filed"] == ""


def test_empty_note_reads_no_print_fields(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], notes={"301": [("0", "301", " ")]})
    _run(_ctx(tmp_path, ehr), "extract_note_text", document_ids=["301"])
    assert "print:301" not in ehr.calls


def test_the_visit_run_reads_no_docdata2(tmp_path):
    ehr = FakeEhr(s09=[_doc("301")], data2={"301": XML})
    ctx, counts, items, lines = _ctx(tmp_path, ehr), {"rows": 0, "rejected": 0}, [], []
    texts, cells = h.move_note(ctx, _doc("301"), list(_doc("301")), False, {}, {}, tmp_path, counts, items, lines)
    assert (texts, cells) == ([], {}) and items[0].reason == "NOTE_EMPTY" and "data2:301" not in ehr.calls


def test_other_practice_note_with_an_ona_addendum_is_moved_with_it(tmp_path):
    """#37 (client 12/28): 'If attached, keep attached. Bring both.' - practice_owned ADDENDUM from S09."""
    ehr = FakeEhr(s09=[_doc("301", owned="ADDENDUM")], notes={"301": [("0", "301", "Outside note"), ("1", "305", "ONA addendum")]})
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", document_ids=["301"])
    assert result.counts["uploaded"] == 2 and not result.items
    assert keys.patient_document_key(CLIENT, "TP-1001", "301", "note.txt", attachment_id="305") in uploader.files


def test_the_visit_run_scope_is_unchanged_by_addendum_ownership():
    assert "ADDENDUM" not in h.IN_SCOPE_OWNERS and "ADDENDUM" in h.DOCUMENT_OWNERS


# ---------- all_notes: every moving note of the batch's patients, found by the agent (3.11.0, full typed-notes pull) ----------

def test_all_notes_reads_every_moving_document_of_the_batch(tmp_path):
    skipped = _doc("302") | {"include_flag": "N"}                       # e.g. a type ONA does not migrate
    ehr = FakeEhr(s09=[_doc("301"), skipped, _doc("303", owned="N") | {"include_flag": "N"},
                       _doc("304", status="U") | {"include_flag": "N"}, _doc("305", owned="ADDENDUM")],
                  notes={"301": [("0", "301", "Typed note")], "305": [("0", "305", "Outside note")]})
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", all_notes=True)
    assert ehr.calls == ["extract:S09", "note:301", "print:301", "note:305", "print:305"]   # only what moves is read
    assert result.counts == {"rows": 2, "uploaded": 2, "excluded": 0, "rejected": 0, "failed": 0, "print_failed": 0}
    assert result.status == "ok" and not result.items
    assert [r["src_document_id"] for r in _part(uploader, "note_text")] == ["301", "305"]


def test_all_notes_document_without_note_text_is_excluded_not_rejected(tmp_path):
    ehr = FakeEhr(s09=[_doc("301"), _doc("302")], notes={"302": [("0", "302", "Typed")]})   # 301: its files move elsewhere
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader), "extract_note_text", all_notes=True)
    assert result.counts["excluded"] == 1 and result.counts["rejected"] == 0 and result.counts["uploaded"] == 1
    assert result.status == "ok" and not result.items                  # one line per document, no item flood
    assert [(r["src_document_id"], r["status"], r["reason"]) for r in _part(uploader, "note_text")] == [
        ("301", "excluded", "NOTE_EMPTY"), ("302", "uploaded", "")]


@pytest.mark.parametrize("params", [{}, {"all_notes": False}, {"all_notes": "yes"}, {"all_notes": True, "document_ids": ["1"]}])
def test_note_text_needs_either_a_document_list_or_all_notes(tmp_path, params):
    result = _run(_ctx(tmp_path, FakeEhr(s09=[_doc("301")])), "extract_note_text", **params)
    assert result.status == "failed" and result.error_code == "BAD_PARAMS"
