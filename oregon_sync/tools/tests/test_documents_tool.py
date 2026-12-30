"""Unit tests for oregon_sync/tools/documents_tool.py: plan / send extract_documents batches through the clinical extract
ledger, verify the uploaded documents in (fake) S3 and build the athena Documents files. Synthetic ids and rows only.
   py -m pytest oregon_sync/tools/tests/test_documents_tool.py -q"""
from __future__ import annotations

import csv
import gzip
import hashlib
import json

import pytest

from oregon_sync.common.protocol import Artifact, Result, decode_command, encode
from oregon_sync.controller.tests.test_athena_documents import KEY_A, KEY_B, SHA_A, SHA_B, meta, write_part
from oregon_sync.controller.tests.test_document_verify import FakeS3 as HeadS3
from oregon_sync.tools import clinical_extract_tool as ext
from oregon_sync.tools import documents_tool as dt
from oregon_sync.tools.tests.test_clinical_extract_tool import _ticks
from oregon_sync.tools.tests.test_query_pack_tool import FakeSqs


def _ids(tmp_path, n=3):
    path = tmp_path / "sample_patients.csv"
    path.write_text("mrn,pm_id\n" + "".join(f"E{i},P{i}\n" for i in range(n)), encoding="utf-8")
    return path


def _reply(status="partial", error_code=None):
    def make(sqs):
        cmd = decode_command(sqs.sent[-1][1])
        bid = cmd.params["batch_id"]
        arts = (Artifact(f"migration/Oregon/sync/{cmd.run_id}/batches/{bid}/attachments/documents.csv.gz", "ab" * 32, 10, 4),) \
            if status != "failed" else ()
        counts = {"rows": 4, "uploaded": 2, "excluded": 1, "rejected": 1, "failed": 0} if arts else {}
        return encode(Result(cmd.command_id, cmd.run_id, "extract_documents", status, counts, arts,
                             error_code=error_code, finished_at="2026-12-03T03:00:00Z"))
    return make


def test_plan_documents_run_from_the_sample_ids(tmp_path):
    runs = tmp_path / "runs"
    assert dt.main(["plan", "--run-id", "docval1", "--runs", str(runs), "--ids-file", str(_ids(tmp_path, 60))]) == 0
    ledger = ext.load(runs, "docval1")
    assert ledger["kind"] == "extract_documents" and ledger["segments"] == []
    assert [len(b["ids"]) for b in ledger["batches"]] == [25, 25, 10]           # DEFAULT_BATCH patients per batch


def test_send_sends_extract_documents_and_a_partial_batch_is_done(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "docval1", ["P1", "P2"], batch_size=1, kind="extract_documents")
    sqs = FakeSqs([[_reply()], [_reply("ok")]])
    summary = ext.send(sqs, "cmd", "res", runs, "docval1", wait_s=600, clock=_ticks())
    cmds = [decode_command(body) for _, body in sqs.sent]
    assert [c.kind for c in cmds] == ["extract_documents"] * 2
    assert cmds[0].params == {"batch_id": "b0001", "pm_patient_ids": ["P1"]}               # no segments
    assert summary == {"done": 2, "failed": 0, "waiting": 0, "pending": 0}
    assert ext.load(runs, "docval1")["batches"][0]["counts"]["rejected"] == 1
    assert ext.status_lines(ext.load(runs, "docval1"))[1] == (
        "done 2, failed 0, waiting 0, pending 0; files: rows 8, uploaded 4, excluded 2, rejected 2, failed 0")


def test_plan_pm_files_run_and_send_extract_pm_files(tmp_path):
    runs = tmp_path / "runs"
    assert dt.main(["plan", "--run-id", "pmf1", "--runs", str(runs), "--ids-file", str(_ids(tmp_path, 2)), "--pm-files",
                    "--batch-size", "1"]) == 0
    ledger = ext.load(runs, "pmf1")
    assert ledger["kind"] == "extract_pm_files" and ledger["segments"] == []
    sqs = FakeSqs([[_reply()], [_reply("ok")]])
    ext.send(sqs, "cmd", "res", runs, "pmf1", wait_s=600, clock=_ticks())
    cmds = [decode_command(body) for _, body in sqs.sent]
    assert [c.kind for c in cmds] == ["extract_pm_files"] * 2 and cmds[0].params == {"batch_id": "b0001",
                                                                                    "pm_patient_ids": ["P0"]}
    lines = ext.status_lines(ext.load(runs, "pmf1"))
    assert "(PM files)" in lines[0] and lines[1].endswith("rows 8, uploaded 4, excluded 2, rejected 2, failed 0")


def test_plan_ehr_images_run(tmp_path):
    runs = tmp_path / "runs"
    assert dt.main(["plan", "--run-id", "img1", "--runs", str(runs), "--ids-file", str(_ids(tmp_path, 2)),
                    "--ehr-images"]) == 0
    ledger = ext.load(runs, "img1")
    assert ledger["kind"] == "extract_ehr_images" and "(embedded images)" in ext.status_lines(ledger)[0]


def _docs(tmp_path, rows):
    path = tmp_path / "docs.csv"
    path.write_text("pm_id,document_id\n" + "".join(f"{p},{d}\n" for p, d in rows), encoding="utf-8")
    return path


def test_note_text_run_carries_each_batchs_document_ids(tmp_path):
    runs = tmp_path / "runs"
    docs = _docs(tmp_path, [("P0", "301"), ("P0", "302"), ("P1", "401"), ("P0", "301")])
    assert dt.main(["plan", "--run-id", "note1", "--runs", str(runs), "--ids-file", str(docs), "--note-text", str(docs),
                    "--batch-size", "1"]) == 0
    ledger = ext.load(runs, "note1")
    assert ledger["kind"] == "extract_note_text"
    assert [(b["ids"], b["document_ids"]) for b in ledger["batches"]] == [(["P0"], ["301", "302"]), (["P1"], ["401"])]
    sqs = FakeSqs([[_reply("ok")], [_reply("ok")]])
    ext.send(sqs, "cmd", "res", runs, "note1", wait_s=600, clock=_ticks())
    cmds = [decode_command(body) for _, body in sqs.sent]
    assert [c.kind for c in cmds] == ["extract_note_text"] * 2
    assert cmds[0].params == {"batch_id": "b0001", "pm_patient_ids": ["P0"], "document_ids": ["301", "302"]}


def test_note_text_run_asks_for_the_pdf_and_gives_the_clinic_lines(tmp_path):
    places = tmp_path / "locations.csv"
    places.write_text("location_id,address,phone\n5,Clinic 1 Main St,(555) 010-0199\n", encoding="utf-8")
    options = dt.pdf_options(places)
    ledger = ext.plan(tmp_path / "runs", "note9", ["P0"], kind="extract_note_text", documents={"P0": ["1"]}, options=options)
    assert ledger["options"] == {"pdf": True, "locations": {"5": ["Clinic 1 Main St", "(555) 010-0199"]}}
    assert ext.command_params(ledger, ledger["batches"][0]) == {
        "batch_id": "b0001", "pm_patient_ids": ["P0"], "document_ids": ["1"], **options}


def test_note_text_batch_closes_before_200_documents(tmp_path):
    documents = {"P0": [str(i) for i in range(150)], "P1": [str(i) for i in range(150, 300)], "P2": ["999"]}
    ledger = ext.plan(tmp_path / "runs", "note2", ["P0", "P1", "P2", "P3"], batch_size=25, kind="extract_note_text",
                      documents=documents)
    assert [b["ids"] for b in ledger["batches"]] == [["P0"], ["P1", "P2"]]                        # P3: no documents
    assert all(len(b["document_ids"]) <= ext.MAX_BATCH_DOCUMENTS for b in ledger["batches"])


def test_patient_with_more_than_200_notes_is_split_over_batches(tmp_path):
    documents = {"P0": [str(i) for i in range(450)], "P1": ["999"]}
    ledger = ext.plan(tmp_path / "runs", "note3", ["P0", "P1"], batch_size=25, kind="extract_note_text", documents=documents)
    assert [(b["ids"], len(b["document_ids"])) for b in ledger["batches"]] == [(["P0"], 200), (["P0"], 200), (["P0", "P1"], 51)]
    assert [d for b in ledger["batches"] for d in b["document_ids"]] == [*documents["P0"], "999"]
    assert ledger["patients"] == 2


def test_note_text_needs_a_document_list_and_only_it_takes_one(tmp_path):
    with pytest.raises(ext.ToolError):
        ext.plan(tmp_path / "r", "n1", ["P0"], kind="extract_note_text")
    with pytest.raises(ext.ToolError):
        ext.plan(tmp_path / "r", "n2", ["P0"], kind="extract_documents", documents={"P0": ["1"]})


def test_document_list_needs_numeric_document_ids(tmp_path):
    with pytest.raises(ext.ToolError):
        dt.documents_from_file(_docs(tmp_path, [("P0", "12a")]))


def test_send_refuses_a_clinical_run(tmp_path, capsys):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1"], batch_size=1)
    assert dt.main(["send", "--run-id", "clin1", "--runs", str(runs)]) == 1
    assert "not a documents run" in capsys.readouterr().err


def test_clinical_runs_are_unchanged(tmp_path):
    ledger = ext.plan(tmp_path / "runs", "clin1", ["P1"], batch_size=1)
    assert ledger["kind"] == "extract_ehr" and ledger["segments"] == list(ext.SEGMENTS)
    with pytest.raises(ext.ToolError):
        ext.plan(tmp_path / "runs", "clin2", ["P1"], kind="extract_pm")


def _fetched(tmp_path, rows_by_batch):
    out = tmp_path / "fetched"
    for batch, rows in rows_by_batch.items():
        write_part(out / batch / "documents.csv.gz", rows)
    return out


def test_verify_checks_every_uploaded_key_and_writes_a_phi_free_file(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "docval1", ["P1"], kind="extract_documents")
    out = _fetched(tmp_path, {"b0001": [meta(), meta("102", "2", KEY_B, SHA_B),
                                        meta("103", "3", status="rejected", reason="FILE_MISSING")],
                              "b0002": [meta("201", "1")]})
    s3 = HeadS3({KEY_A: (10, SHA_A, False)})
    assert dt.verify(s3, "bucket", runs, "docval1", out) == {"verified": 1, "missing": 1, "mismatch": 0}
    with (runs / "docval1" / "verify.csv").open(newline="", encoding="utf-8") as fh:
        assert list(csv.reader(fh)) == [["s3_key", "result"], [KEY_A, "verified"], [KEY_B, "missing"]]
    assert sorted(k for _, k, _ in s3.calls) == sorted([KEY_A, KEY_B])


def test_build_needs_verify_first_and_writes_the_load(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "docval1", ["P1"], kind="extract_documents")
    out = _fetched(tmp_path, {"b0001": [meta(), meta("102", "2", KEY_B, SHA_B)]})
    with pytest.raises(ext.ToolError, match="verify"):
        dt.build(runs, "docval1", out, "bucket", "IDENTITY", tmp_path / "load")
    dt.verify(HeadS3({KEY_A: (10, SHA_A, False), KEY_B: (10, SHA_B, False)}), "bucket", runs, "docval1", out)
    counts = dt.build(runs, "docval1", out, "bucket", "IDENTITY", tmp_path / "load")
    assert counts.delivered == 2 and (tmp_path / "load" / "documents" / "Documents_0001.csv").is_file()


def _rejects_fixture(tmp_path):
    return _fetched(tmp_path, {
        "b0001": [meta(), meta("102", "2", status="rejected", reason="UNSUPPORTED_FORMAT", src_file_extension="docx"),
                  meta("103", "3", status="rejected", reason="OVER_PAGE_LIMIT", src_file_extension="pdf"),
                  meta("104", "4", status="excluded", include_flag="N",
                       exclude_reason="not signed (unsigned / on hold / in progress) - review")],
        "b0002": [meta("201", "1", status="rejected", reason="OVER_SIZE_LIMIT", src_file_extension="pdf"),
                  meta("202", "2", status="failed", reason="FILE_LOCKED", src_file_extension="pdf"),
                  meta("203", "3", status="rejected", reason="UNSUPPORTED_FORMAT", src_file_extension="docx")]})


def test_rejects_report_lists_every_rejected_file_with_a_reason_and_an_action(tmp_path):
    out = _rejects_fixture(tmp_path)
    counts = dt.rejects(out, tmp_path / "report")
    with (tmp_path / "report" / dt.REJECTS_FILE).open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0]) == list(dt.REJECT_COLUMNS)
    assert [(r["Document ID"], r["Reason Code"]) for r in rows] == [
        ("102", "UNSUPPORTED_FORMAT"), ("103", "OVER_PAGE_LIMIT"), ("201", "OVER_SIZE_LIMIT"), ("203", "UNSUPPORTED_FORMAT")]
    first = rows[0]
    assert first["Legacy Patient ID"] == "TP-1001" and first["File Type"] == "docx" and first["Attachment ID"] == "2"
    assert ".docx" in first["Reason"] and "PDF" in first["Reason"] and first["Client Action"]
    assert "175" in rows[1]["Reason"] and "50 MB" in rows[2]["Reason"]
    assert [r["File in S3"] for r in rows] == ["N"] * 4
    assert counts == {"rejected": 4, "failed_retry_later": 1, "excluded_by_rule": 1, "uploaded": 1}


def test_rejects_report_shows_size_pages_and_whether_the_file_is_in_s3(tmp_path):
    out = _fetched(tmp_path, {"b0001": [meta("301", "1", status="rejected", reason="OVER_PAGE_LIMIT", s3_key=KEY_B,
                                             sha256=SHA_B, size=str(3 * 1024 * 1024), pages="180")]})
    dt.rejects(out, tmp_path / "report")
    with (tmp_path / "report" / dt.REJECTS_FILE).open(newline="", encoding="utf-8") as fh:
        row = next(csv.DictReader(fh))
    assert (row["Size (MB)"], row["Pages"], row["File in S3"]) == ("3.0", "180", "Y")


def test_rejects_report_carries_no_names_birth_dates_or_file_paths(tmp_path):
    dt.rejects(_rejects_fixture(tmp_path), tmp_path / "report")
    for name in (dt.REJECTS_FILE, dt.REJECTS_SUMMARY):
        text = (tmp_path / "report" / name).read_text(encoding="utf-8")
        assert not any(s in text for s in ("TESTPATIENT", "TEST,", "01/15/1970", "Scan_", "\\\\server", "DOCTOR"))


def test_rejects_summary_counts_by_reason_and_file_type_without_patient_ids(tmp_path):
    dt.rejects(_rejects_fixture(tmp_path), tmp_path / "report")
    with (tmp_path / "report" / dt.REJECTS_SUMMARY).open(newline="", encoding="utf-8") as fh:
        rows = {(r["group"], r["reason_code"], r["file_type"]): int(r["count"]) for r in csv.DictReader(fh)}
    assert rows[("rejected", "UNSUPPORTED_FORMAT", "docx")] == 2 and rows[("rejected", "OVER_SIZE_LIMIT", "pdf")] == 1
    assert rows[("failed - we retry", "FILE_LOCKED", "pdf")] == 1
    assert rows[("left out by rule", "not signed (unsigned / on hold / in progress) - review", "")] == 1
    assert "TP-1001" not in (tmp_path / "report" / dt.REJECTS_SUMMARY).read_text(encoding="utf-8")


def test_every_agent_reject_reason_has_client_wording():
    from oregon_sync.common.protocol import REASONS
    agent_rejects = {"FILE_REF_NOT_SUPPORTED", "UNSUPPORTED_FORMAT", "OVER_SIZE_LIMIT", "OVER_PAGE_LIMIT",
                     "PAGE_COUNT_UNREADABLE", "FILE_MISSING", "FILE_EMPTY", "PATH_OUTSIDE_ROOT", "DOCUMENT_KEY_INVALID"}
    assert agent_rejects <= set(REASONS) | {"PATH_OUTSIDE_ROOT"}
    assert agent_rejects <= set(dt.REJECT_WORDING)


def test_build_cli_placeholder_identity_is_marked_as_test(tmp_path, capsys):
    runs = tmp_path / "runs"
    ext.plan(runs, "docval1", ["P1"], kind="extract_documents")
    out = _fetched(tmp_path, {"b0001": [meta()]})
    dt.verify(HeadS3({KEY_A: (10, SHA_A, False)}), "bucket", runs, "docval1", out)
    assert dt.main(["build", "--run-id", "docval1", "--runs", str(runs), "--out", str(out), "--bucket", "slh-rpa-intg",
                    "--placeholder-identity", "--load", str(tmp_path / "load")]) == 0
    printed = capsys.readouterr().out
    assert "TEST BUILD" in printed and "delivered 1" in printed and "TESTPATIENT" not in printed
    recon = json.loads((tmp_path / "load" / "reconciliation.json").read_text(encoding="utf-8"))
    assert recon["documents"]["identity_name"] == dt.PLACEHOLDER_IDENTITY


def test_build_cli_needs_an_identity(tmp_path):
    with pytest.raises(SystemExit):
        dt.main(["build", "--run-id", "docval1", "--out", str(tmp_path), "--bucket", "b"])


def test_fetch_downloads_the_metadata_parts(tmp_path):
    from oregon_sync.tools.tests.test_query_pack_tool import FakeS3
    runs = tmp_path / "runs"
    ext.plan(runs, "docval1", ["P1"], kind="extract_documents")
    data = gzip.compress(b"a,b\n1,2\n")
    key = "migration/Oregon/sync/docval1/batches/b0001/attachments/documents.csv.gz"
    ledger = ext.load(runs, "docval1")
    ledger["batches"][0].update(status="done", artifacts=[{"s3_key": key, "sha256": hashlib.sha256(data).hexdigest(),
                                                           "size": len(data), "rows": 1}])
    ext.save(runs, ledger)
    s3 = FakeS3()
    s3.objects[key] = data
    assert ext.fetch(s3, "bucket", runs, "docval1", tmp_path / "f") == (1, 0)
    assert dt.part_files(tmp_path / "f") == [tmp_path / "f" / "b0001" / "documents.csv.gz"]




# ---------- documents left out by the owner / signer rule: listed, never shipped (user 12/03, B3 / ESIG)

NOT_OWNED = "document not owned or signed by a practice user"


def _external_fixture(tmp_path):
    return _fetched(tmp_path, {"b0001": [
        meta(), meta("501", "1", status="excluded", include_flag="N", exclude_reason=NOT_OWNED, src_owner_pvid="900001",
                     src_signer_pvid="", src_doc_type="Signed Consents", src_file_extension="pdf"),
        meta("502", "2", status="excluded", include_flag="N", exclude_reason=NOT_OWNED, src_owner_pvid="900001",
             src_signer_pvid="900002", src_doc_type="Lab Report", src_file_extension="tif"),
        meta("503", "3", status="excluded", include_flag="N", exclude_reason="addendum - added to parent",
             src_owner_pvid="900003")]})


def test_external_user_documents_lists_every_not_owned_document_with_its_owner_and_signer_ids(tmp_path):
    counts = dt.rejects(_external_fixture(tmp_path), tmp_path / "report")
    with (tmp_path / "report" / dt.EXTERNAL_FILE).open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0]) == list(dt.EXTERNAL_COLUMNS)
    assert [(r["Document ID"], r["Owner User ID"], r["Signer User ID"], r["Document Type"], r["File Type"]) for r in rows] \
        == [("501", "900001", "", "Signed Consents", "pdf"), ("502", "900001", "900002", "Lab Report", "tif")]
    assert rows[0]["Legacy Patient ID"] == "TP-1001" and counts["external_user_documents"] == 2


def test_external_user_owners_counts_documents_by_owner_account_without_patient_ids(tmp_path):
    dt.rejects(_external_fixture(tmp_path), tmp_path / "report")
    with (tmp_path / "report" / dt.EXTERNAL_OWNERS).open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows == [{"owner_user_id": "900001", "documents": "2", "patients": "1"}]
    text = (tmp_path / "report" / dt.EXTERNAL_OWNERS).read_text(encoding="utf-8")
    assert "TP-1001" not in text and "TESTPATIENT" not in text


def test_external_user_documents_carry_no_names_birth_dates_or_file_paths(tmp_path):
    dt.rejects(_external_fixture(tmp_path), tmp_path / "report")
    text = (tmp_path / "report" / dt.EXTERNAL_FILE).read_text(encoding="utf-8")
    assert not any(s in text for s in ("TESTPATIENT", "01/15/1970", "Scan_", "\\\\server", "DOCTOR"))


def test_build_cli_reads_pm_appointment_types_for_visit_labels(tmp_path, capsys):
    runs = tmp_path / "runs"
    ext.plan(runs, "docval1", ["P1"], kind="extract_documents")
    out = _fetched(tmp_path, {"b0001": [meta()]})
    dt.verify(HeadS3({KEY_A: (10, SHA_A, False)}), "bucket", runs, "docval1", out)
    appts = tmp_path / "appts.csv"
    appts.write_text("Client Record Number,Appointment Date,Start Time,Appointment Type,Canceled\n", encoding="utf-8")
    assert dt.main(["build", "--run-id", "docval1", "--runs", str(runs), "--out", str(out), "--bucket", "slh-rpa",
                    "--identity-name", "slh-rpa", "--appointments", str(appts), "--load", str(tmp_path / "load")]) == 0
    recon = json.loads((tmp_path / "load" / "reconciliation.json").read_text(encoding="utf-8"))
    assert recon["documents"]["pm_appointment_types"] is True and recon["documents"]["identity_name"] == "slh-rpa"


def test_build_cli_stops_on_an_appointments_file_without_the_columns(tmp_path, capsys):
    runs = tmp_path / "runs"
    ext.plan(runs, "docval1", ["P1"], kind="extract_documents")
    out = _fetched(tmp_path, {"b0001": [meta()]})
    dt.verify(HeadS3({KEY_A: (10, SHA_A, False)}), "bucket", runs, "docval1", out)
    appts = tmp_path / "appts.csv"
    appts.write_text("a,b\n", encoding="utf-8")
    assert dt.main(["build", "--run-id", "docval1", "--runs", str(runs), "--out", str(out), "--bucket", "slh-rpa",
                    "--identity-name", "slh-rpa", "--appointments", str(appts), "--load", str(tmp_path / "load")]) == 1
    assert "APPOINTMENT_COLUMNS_MISSING" in capsys.readouterr().err


def test_plan_with_a_documents_bucket_sends_it_with_every_batch(tmp_path):
    runs = tmp_path / "runs"
    assert dt.main(["plan", "--run-id", "pmf2", "--runs", str(runs), "--ids-file", str(_ids(tmp_path, 2)), "--pm-files",
                    "--batch-size", "1", "--documents-bucket", "slh-rpa"]) == 0
    sqs = FakeSqs([[_reply()], [_reply("ok")]])
    ext.send(sqs, "cmd", "res", runs, "pmf2", wait_s=600, clock=_ticks())
    cmds = [decode_command(body) for _, body in sqs.sent]
    assert [c.params["documents_bucket"] for c in cmds] == ["slh-rpa", "slh-rpa"]


def test_plan_refuses_a_bucket_that_is_not_an_oregon_bucket(tmp_path):
    with pytest.raises(SystemExit):
        dt.main(["plan", "--run-id", "x1", "--runs", str(tmp_path / "runs"), "--ids-file", str(_ids(tmp_path, 1)),
                 "--documents-bucket", "other-bucket"])


def test_verify_and_build_use_the_runs_documents_bucket(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "docval2", ["P1"], kind="extract_documents", options={"documents_bucket": "slh-rpa"})
    assert dt.documents_bucket(runs, "docval2", None) == "slh-rpa"
    assert dt.documents_bucket(runs, "docval2", "slh-rpa") == "slh-rpa"
    with pytest.raises(ext.ToolError, match="slh-rpa"):
        dt.documents_bucket(runs, "docval2", "slh-rpa-intg")


def test_a_run_without_a_documents_bucket_uses_the_default_bucket(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "docval3", ["P1"], kind="extract_documents")
    assert dt.documents_bucket(runs, "docval3", None) == dt.tool.DEFAULTS["bucket"]
    assert dt.documents_bucket(runs, "docval3", "slh-rpa-intg") == "slh-rpa-intg"


def test_all_notes_run_lets_the_agent_find_the_notes_of_each_patient_batch(tmp_path):
    runs = tmp_path / "runs"
    ids = tmp_path / "ids.csv"
    ids.write_text("pm_id\nP0\nP1\nP2\n", encoding="utf-8")
    assert dt.main(["plan", "--run-id", "notes1", "--runs", str(runs), "--ids-file", str(ids), "--all-notes",
                    "--batch-size", "2"]) == 0
    ledger = ext.load(runs, "notes1")
    assert ledger["kind"] == "extract_note_text" and ledger["options"] == {"all_notes": True}
    assert [b["ids"] for b in ledger["batches"]] == [["P0", "P1"], ["P2"]]
    assert ext.command_params(ledger, ledger["batches"][0]) == {
        "batch_id": "b0001", "pm_patient_ids": ["P0", "P1"], "all_notes": True}


def test_all_notes_and_a_document_list_cannot_be_combined(tmp_path):
    with pytest.raises(ext.ToolError):
        ext.plan(tmp_path / "runs", "n2", ["P0"], kind="extract_note_text", documents={"P0": ["1"]},
                 options={"all_notes": True})
    with pytest.raises(ext.ToolError):
        ext.plan(tmp_path / "runs", "n3", ["P0"], kind="extract_documents", options={"all_notes": True})
