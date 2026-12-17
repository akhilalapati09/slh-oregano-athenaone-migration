"""Unit tests for the extract_documents handler (oregon_sync/agent/handlers.py): EHR_S11 rows for a batch of patients ->
accepted attached files uploaded to <patient id>/<document id>_<original name>, one metadata part per batch, rejects reported with codes.
The EHR source is a fake writing synthetic S11 rows (TESTPATIENT); files are synthetic, in tmp_path; the uploader is a fake.
   py -m pytest oregon_sync/agent/tests/test_extract_documents.py -q"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
from contextlib import contextmanager
from datetime import datetime, time
from pathlib import Path

import pytest
from pypdf import PdfWriter

from oregon_sync.agent import handlers as h
from oregon_sync.agent.sources import ehr as ehr_source
from oregon_sync.agent.tests.test_handlers import FakePm, FakeUploader
from oregon_sync.agent.uploader import UploadError
from oregon_sync.common import keys
from oregon_sync.common.protocol import Command, decode_result, encode

CLIENT, RUN = "acme", "run1"
IN_WINDOW, OUT_OF_WINDOW = datetime(2026, 12, 2, 20, 0), datetime(2026, 12, 2, 12, 0)
S11 = ["Record Number Category 1", "Client Record Number 1", "Last Name", "First Name", "Middle Name", "DOB", "Legal Sex",
       "Department", "Document Date/Time", "Document Category", "Document Label", "Internal Notes/Description", "Notes",
       "src_ehr_mrn", "src_document_id", "src_extref_id", "src_master_document_id", "src_reference_type", "src_file_ref",
       "src_file_extension", "src_doc_type", "src_status", "practice_owned", "include_flag", "exclude_reason",
       "src_owner_pvid", "src_signer_pvid", "src_confidentiality"]
PHI = ("TESTPATIENT", "01/15/1970", "Scan_TESTPATIENT")
USERS = ("1000000000000001",)


def _pdf_bytes(pages: int = 1, marker: str = "") -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    writer.add_metadata({"/Title": marker or "synthetic"})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class FakeDocEhr:
    """Writes the given S11 rows as the runner would (EHR_S11_attached_files.csv.gz)."""

    def __init__(self, rows: list[dict], user_pvids=USERS):
        self.rows, self.user_pvids = rows, tuple(user_pvids)
        self.calls: list[str] = []
        self.limit_calls: list[str] = []

    @contextmanager
    def limits(self, call_timeout_ms: int, max_attempts: int, total_s: float):
        self.limit_calls.append(f"{call_timeout_ms}:{max_attempts}:{total_s}")
        yield self

    def extract(self, pm_patient_ids, out_dir: Path, segments=()) -> dict[str, int]:
        self.calls.append(f"extract:{','.join(segments)}")
        assert not out_dir.exists()
        out_dir.mkdir(parents=True)
        with gzip.open(out_dir / "EHR_S11_attached_files.csv.gz", "wt", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, S11)
            w.writeheader()
            w.writerows({c: r.get(c, "") for c in S11} for r in self.rows)
        return {"EHR_S11_attached_files": len(self.rows)}


def _row(doc: str, ref: str, file_ref: str, include: str = "Y") -> dict:
    return {"Record Number Category 1": "Legacy Patient ID", "Client Record Number 1": "TP-1001", "Last Name": "TESTPATIENT",
            "DOB": "01/15/1970", "Document Date/Time": "03/04/2020 10:30", "Document Category": "Lab Result",
            "src_document_id": doc, "src_extref_id": ref, "src_file_ref": file_ref, "include_flag": include,
            "exclude_reason": "" if include == "Y" else "not signed (unsigned / on hold / in progress) - review"}


def _share(tmp_path: Path, files: dict[str, bytes]) -> Path:
    share = tmp_path / "share"
    share.mkdir(exist_ok=True)
    for name, data in files.items():
        (share / name).write_bytes(data)
    return share


def _ctx(tmp_path: Path, ehr, uploader=None, roots=None, now=IN_WINDOW):
    return h.AgentContext(client=CLIENT, pm=FakePm(), ehr=ehr, attachments_root=None, manifest_file=None,
                          uploader=uploader or FakeUploader(), work_dir=tmp_path / "work", window=(time(19), time(6)),
                          now=lambda: now, document_roots=tuple(roots if roots is not None else [str(tmp_path / "share")]))


def _run(ctx, command_id: str = "c1", **params):
    params = {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], **params}
    result = h.REGISTRY["extract_documents"](Command(command_id, RUN, "extract_documents", params, "2026-12-02T00:00:00Z"),
                                             ctx)
    body = encode(result)
    assert not [p for p in PHI if p in body]
    assert decode_result(body) == result
    return result


def _part(uploader: FakeUploader, run: str = RUN) -> list[dict]:
    data = uploader.files[keys.part_key(CLIENT, run, "b1", "attachments", "documents.csv.gz")]
    return list(csv.DictReader(io.StringIO(gzip.decompress(data).decode("utf-8"))))


def test_uploads_accepted_and_reports_rejects(tmp_path):
    pdf = _pdf_bytes(2)
    share = _share(tmp_path, {"Scan_TESTPATIENT.pdf": pdf, "note.docx": b"PK"})
    rows = [_row("101", "1", str(share / "Scan_TESTPATIENT.pdf")), _row("102", "2", str(share / "note.docx")),
            _row("103", "3", str(share / "gone.pdf")), _row("104", "4", str(share / "Scan_TESTPATIENT.pdf"), include="N")]
    ehr, uploader = FakeDocEhr(rows), FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader))
    sha = hashlib.sha256(pdf).hexdigest()
    doc_key = _key("101", "Scan_TESTPATIENT.pdf")
    docx_key = _key("102", "note.docx")                                   # athena refuses .docx: shipped anyway
    part_key = keys.part_key(CLIENT, RUN, "b1", "attachments", "documents.csv.gz")
    assert doc_key == f"{CLIENT}/sync/documents/TP-1001/101_Scan_TESTPATIENT.pdf"
    assert uploader.uploaded_keys() == [doc_key, docx_key, part_key] and ehr.calls == ["extract:S11"]   # 104: out of scope
    assert result.counts == {"rows": 4, "uploaded": 1, "excluded": 1, "rejected": 2, "failed": 0}
    assert result.status == "partial" and [a.s3_key for a in result.artifacts] == [part_key]
    assert sorted((i.ref, i.status, i.reason) for i in result.items) == [
        ("102:2", "rejected", "UNSUPPORTED_FORMAT"), ("103:3", "rejected", "FILE_MISSING")]
    part = _part(uploader)
    assert list(part[0]) == S11 + list(h.METADATA_DOC_EXTRA)
    assert [(r["src_document_id"], r["status"], r["reason"], r["s3_key"]) for r in part] == [
        ("101", "uploaded", "", doc_key), ("102", "rejected", "UNSUPPORTED_FORMAT", docx_key),
        ("103", "rejected", "FILE_MISSING", ""), ("104", "excluded", "", "")]
    assert (part[0]["sha256"], part[0]["size"], part[0]["pages"]) == (sha, str(len(pdf)), "2")
    limits = h.DOCUMENT_LIMITS
    assert ehr.limit_calls == [f"{limits.call_timeout_ms}:{limits.max_attempts}:{limits.total_s}"]
    assert not (tmp_path / "work" / "c1").exists()


def _key(doc: str, name: str, attachment: str = "", patient: str = "TP-1001") -> str:
    return keys.patient_document_key(CLIENT, patient, doc, name, attachment_id=attachment)


def test_same_file_in_two_documents_is_uploaded_once_per_document(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes()})
    ehr = FakeDocEhr([_row("101", "1", str(share / "a.pdf")), _row("202", "9", str(share / "A.PDF"))])
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader))
    doc_keys = [k for k in uploader.uploaded_keys() if "/documents/" in k]
    assert doc_keys == [_key("101", "a.pdf"), _key("202", "A.pdf")]
    assert [r["s3_key"] for r in _part(uploader)] == doc_keys and result.status == "ok"
    assert result.counts["uploaded"] == 2


def test_same_file_twice_in_one_document_is_uploaded_once(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes()})
    uploader = FakeUploader()
    _run(_ctx(tmp_path, FakeDocEhr([_row("101", "1", str(share / "a.pdf")), _row("101", "2", str(share / "a.pdf"))]),
              uploader))
    assert [k for k in uploader.uploaded_keys() if "/documents/" in k] == [_key("101", "a.pdf")]
    assert [r["s3_key"] for r in _part(uploader)] == [_key("101", "a.pdf")] * 2


def test_two_files_with_one_name_in_one_document_are_told_apart_by_attachment_id(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes(marker="a")})
    (share / "sub").mkdir()
    (share / "sub" / "a.pdf").write_bytes(_pdf_bytes(marker="b"))
    uploader = FakeUploader()
    rows = [_row("101", "1", str(share / "a.pdf")), _row("101", "2", str(share / "sub" / "a.pdf"))]
    _run(_ctx(tmp_path, FakeDocEhr(rows), uploader))
    assert [r["s3_key"] for r in _part(uploader)] == [_key("101", "a.pdf"), _key("101", "a.pdf", attachment="2")]


def test_files_over_athena_limits_are_shipped_as_rejected_with_size_and_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(h.document_files, "MAX_PAGES", 1)
    big = _pdf_bytes(2)
    share = _share(tmp_path, {"long.pdf": big, "fake.pdf": b"hello"})
    uploader = FakeUploader()
    rows = [_row("101", "1", str(share / "long.pdf")), _row("102", "2", str(share / "fake.pdf"))]
    result = _run(_ctx(tmp_path, FakeDocEhr(rows), uploader))
    part = _part(uploader)
    assert [(r["status"], r["reason"], r["s3_key"], r["size"], r["pages"]) for r in part] == [
        ("rejected", "OVER_PAGE_LIMIT", _key("101", "long.pdf"), str(len(big)), "2"),
        ("rejected", "PAGE_COUNT_UNREADABLE", _key("102", "fake.pdf"), "5", "")]
    assert uploader.files[_key("102", "fake.pdf")] == b"hello" and part[1]["sha256"]
    assert result.counts == {"rows": 2, "uploaded": 0, "excluded": 0, "rejected": 2, "failed": 0}
    assert not (tmp_path / "work" / "c1").exists()


def test_a_patient_id_unusable_in_a_key_is_rejected_and_not_uploaded(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes()})
    row = {**_row("101", "1", str(share / "a.pdf")), "Client Record Number 1": "TP 1001"}
    uploader = FakeUploader()
    result = _run(_ctx(tmp_path, FakeDocEhr([row]), uploader))
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("101:1", "rejected", "DOCUMENT_KEY_INVALID")]
    assert [k for k in uploader.uploaded_keys() if "/documents/" in k] == []


def test_transient_upload_error_propagates_for_a_retry(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes()})
    uploader = FakeUploader()
    uploader.fail[".pdf"] = UploadError("SlowDown", transient=True)
    with pytest.raises(UploadError) as err:
        _run(_ctx(tmp_path, FakeDocEhr([_row("101", "1", str(share / "a.pdf"))]), uploader))
    assert err.value.transient and not (tmp_path / "work" / "c1").exists()


def test_permanent_upload_error_fails_row_only(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes(marker="a"), "b.png": b"\x89PNG"})
    uploader = FakeUploader()
    uploader.fail[".pdf"] = UploadError("AccessDenied", transient=False)
    result = _run(_ctx(tmp_path, FakeDocEhr([_row("101", "1", str(share / "a.pdf")), _row("102", "2", str(share / "b.png"))]),
                       uploader))
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("101:1", "failed", "UPLOAD_FAILED")]
    assert result.counts == {"rows": 2, "uploaded": 1, "excluded": 0, "rejected": 0, "failed": 1}


def test_locked_file_fails_row_only(tmp_path, monkeypatch):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes()})
    monkeypatch.setattr(h.document_files, "copy_guarded", lambda *a, **k: "FILE_LOCKED")
    result = _run(_ctx(tmp_path, FakeDocEhr([_row("101", "1", str(share / "a.pdf"))])))
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("101:1", "failed", "FILE_LOCKED")]


def test_outside_window_refused(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes()})
    ehr, uploader = FakeDocEhr([_row("101", "1", str(share / "a.pdf"))]), FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader, now=OUT_OF_WINDOW))
    assert (result.status, result.error_code) == ("failed", "OUTSIDE_WINDOW") and ehr.calls == [] and uploader.calls == []


def test_delta_phase_ignores_window(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes()})
    result = _run(_ctx(tmp_path, FakeDocEhr([_row("101", "1", str(share / "a.pdf"))]), now=OUT_OF_WINDOW), phase="delta")
    assert result.status == "ok" and result.counts["uploaded"] == 1


def test_no_document_roots_refused_bad_params(tmp_path):
    ehr = FakeDocEhr([])
    result = _run(_ctx(tmp_path, ehr, roots=[]))
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS") and ehr.calls == []


def test_a_file_on_an_unreachable_share_fails_alone_and_the_rest_continue(tmp_path):
    pdf = _pdf_bytes(1)
    share = _share(tmp_path, {"a.pdf": pdf})
    gone = tmp_path / "offline-share"
    rows = [_row("101", "1", str(share / "a.pdf")), _row("102", "2", str(gone / "b.pdf"))]
    ehr, uploader = FakeDocEhr(rows), FakeUploader()
    result = _run(_ctx(tmp_path, ehr, uploader, roots=[str(share), str(gone)]))
    assert result.counts == {"rows": 2, "uploaded": 1, "excluded": 0, "rejected": 0, "failed": 1}
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("102:2", "failed", "ROOT_UNAVAILABLE")]
    assert [r["reason"] for r in _part(uploader)] == ["", "ROOT_UNAVAILABLE"]


def test_only_the_shares_a_batch_uses_are_probed_once_and_remembered(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes(1), "b.pdf": _pdf_bytes(1, "b")})
    probed: list[str] = []
    probe = h.document_files.RootProbe(ttl_s=900, clock=lambda: 0.0,
                                       is_dir=lambda root: probed.append(root) or Path(root).is_dir())
    unused = str(tmp_path / "never-used-share")
    ctx = _ctx(tmp_path, FakeDocEhr([_row("101", "1", str(share / "a.pdf")), _row("102", "2", str(share / "b.pdf"))]),
               roots=[str(share), unused])
    ctx.root_probe = probe
    _run(ctx)
    _run(ctx, command_id="c2")
    assert probed == [str(share)]                                  # unused root never touched; second command cached


def test_a_remembered_answer_expires(tmp_path):
    now = [0.0]
    calls: list[str] = []
    probe = h.document_files.RootProbe(ttl_s=900, clock=lambda: now[0], is_dir=lambda r: calls.append(r) or False)
    assert probe.reachable("\\SRV\\SHARE") is False and probe.reachable("\\SRV\\SHARE") is False
    now[0] = 901.0
    probe.reachable("\\SRV\\SHARE")
    assert len(calls) == 2


def test_no_user_list_refused(tmp_path):
    """Without the client's user list S11 would not exclude other organizations' documents: never upload then."""
    _share(tmp_path, {})
    ehr = FakeDocEhr([], user_pvids=())
    result = _run(_ctx(tmp_path, ehr))
    assert (result.status, result.error_code) == ("failed", "USER_LIST_MISSING") and ehr.calls == []


@pytest.mark.parametrize("params", [{"pm_patient_ids": []}, {"pm_patient_ids": ["bad id!"]}, {"batch_id": "a/b"},
                                    {"segments": ["S11"]}, {"phase": 3}])
def test_bad_params_refused(tmp_path, params):
    _share(tmp_path, {})
    ehr = FakeDocEhr([])
    result = _run(_ctx(tmp_path, ehr), **params)
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS") and ehr.calls == []


def test_result_has_no_file_ref_or_names(tmp_path):
    share = _share(tmp_path, {"Scan_TESTPATIENT.pdf": b"not a pdf"})
    rows = [_row("101", "1", str(share / "Scan_TESTPATIENT.pdf")), _row("x y", "TESTPATIENT", str(share / "missing.tif"))]
    result = _run(_ctx(tmp_path, FakeDocEhr(rows)))
    body = encode(result)
    assert str(share) not in body and "Scan_TESTPATIENT" not in body and "missing.tif" not in body
    assert [i.ref for i in result.items] == ["101:1", "row-2"]


def test_extract_ehr_still_refuses_s11(tmp_path):
    ehr = FakeDocEhr([])
    result = h.REGISTRY["extract_ehr"](Command("c1", RUN, "extract_ehr", {"batch_id": "b1", "pm_patient_ids": ["TP-1001"],
                                                                          "segments": ["S11"]}, "t"), _ctx(tmp_path, ehr))
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS") and ehr.calls == []
    assert "S11" in ehr_source.DOCUMENT_SEGMENTS and "S11" not in ehr_source.RUNNER_SEGMENTS


def test_rerun_same_batch_same_keys(tmp_path):
    """Review focus 5: a re-run after a crash writes the same document keys and overwrites the same part key."""
    share = _share(tmp_path, {"a.pdf": _pdf_bytes(marker="a"), "b.jpg": b"\xff\xd8synthetic"})
    rows = [_row("101", "1", str(share / "a.pdf")), _row("102", "2", str(share / "b.jpg"))]
    first, second = FakeUploader(), FakeUploader()
    _run(_ctx(tmp_path, FakeDocEhr(rows), first), command_id="c1")
    _run(_ctx(tmp_path, FakeDocEhr(rows), second), command_id="c2")
    assert first.uploaded_keys() == second.uploaded_keys() and len(first.uploaded_keys()) == 3
    assert _part(first) == _part(second)


def test_missing_s11_columns_is_query_failed(tmp_path):
    class Broken(FakeDocEhr):
        def extract(self, pm_patient_ids, out_dir, segments=()):
            out_dir.mkdir(parents=True)
            (out_dir / "EHR_S11_attached_files.csv.gz").write_bytes(gzip.compress(b"a,b\n1,2\n"))
            return {"EHR_S11_attached_files": 1}
    _share(tmp_path, {})
    result = _run(_ctx(tmp_path, Broken([])))
    assert (result.status, result.error_code) == ("failed", "QUERY_FAILED")


def test_low_disk_fails_the_files_for_a_later_retry_and_copies_nothing(tmp_path):
    share = _share(tmp_path, {"a.pdf": _pdf_bytes()})
    uploader = FakeUploader()
    ctx = _ctx(tmp_path, FakeDocEhr([_row("101", "1", str(share / "a.pdf"))]), uploader)
    ctx.free_bytes = lambda path: h.MIN_FREE_BYTES - 1
    result = _run(ctx)
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("101:1", "failed", "DISK_LOW")]
    assert [k for k in uploader.uploaded_keys() if "/documents/" in k] == []
    assert h.MIN_FREE_BYTES == 2 * 1024**3
