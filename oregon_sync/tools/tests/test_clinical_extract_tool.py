"""Unit tests for oregon_sync/tools/clinical_extract_tool.py: plan batches of PM patient ids, send extract_ehr commands over
(fake) SQS, record results in the ledger, fetch the batch files from (fake) S3 and verify them. Synthetic ids only.
   py -m pytest oregon_sync/tools/tests/test_clinical_extract_tool.py -q"""
from __future__ import annotations

import csv
import gzip
import hashlib
import json

import pytest

from oregon_sync.common import keys
from oregon_sync.common.protocol import Artifact, Result, decode_command, encode
from oregon_sync.tools import clinical_extract_tool as ext
from oregon_sync.tools.tests.test_query_pack_tool import FakeS3, FakeSqs


def _crn(path, pm_ids, ehr=2):
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Patient ID", "Last Name", "Record Number Category", "Client Record Number"])
        for i, pm in enumerate(pm_ids):
            w.writerow(["", "X", "Legacy Patient ID", pm])
            if i < ehr:
                w.writerow(["", "X", "Legacy EHR ID", f"E{i}"])
    return path


def _ticks(step=20):
    return iter(range(0, 10**7, step)).__next__


# ---------- plan
def test_ids_file_reads_the_pm_id_column_unique_in_order_skipping_blanks(tmp_path):
    path = tmp_path / "sample.csv"
    path.write_text("mrn,pm_id,scenarios\nE1,P2,a\nE2,P1,b\nE3,,c\nE4,P2,d\n", encoding="utf-8")
    assert ext.ids_from_file(path) == ["P2", "P1"]


def test_ids_file_refuses_a_bad_id_or_a_missing_column(tmp_path):
    (tmp_path / "a.csv").write_text("pm_id\nP1\nbad id!\n", encoding="utf-8")
    with pytest.raises(ext.ToolError, match="line 3 .*not a valid PM id"):
        ext.ids_from_file(tmp_path / "a.csv")
    (tmp_path / "b.csv").write_text("mrn\nE1\n", encoding="utf-8")
    with pytest.raises(ext.ToolError, match="pm_id"):
        ext.ids_from_file(tmp_path / "b.csv")


def test_cli_plan_takes_crn_or_ids_file_not_both(tmp_path):
    ids = tmp_path / "sample.csv"
    ids.write_text("pm_id\nP1\nP2\n", encoding="utf-8")
    assert ext.main(["plan", "--run-id", "val1", "--runs", str(tmp_path / "runs"), "--ids-file", str(ids)]) == 0
    ledger = json.loads((tmp_path / "runs" / "val1" / "ledger.json").read_text(encoding="utf-8"))
    assert [b["ids"] for b in ledger["batches"]] == [["P1", "P2"]]
    with pytest.raises(SystemExit):
        ext.main(["plan", "--run-id", "val2", "--runs", str(tmp_path / "runs"), "--ids-file", str(ids),
                  "--crn", str(ids)])


def test_patient_ids_are_the_pm_ids_only_unique_in_order(tmp_path):
    path = _crn(tmp_path / "crn.csv", ["P1", "P2", "P1", "P3"])
    assert ext.pm_patient_ids(path) == ["P1", "P2", "P3"]


def test_bad_id_or_missing_column_is_refused(tmp_path):
    with pytest.raises(ext.ToolError, match="not a valid PM id"):
        ext.pm_patient_ids(_crn(tmp_path / "a.csv", ["P1", "bad id!"]))
    (tmp_path / "b.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    with pytest.raises(ext.ToolError, match="Client Record Number"):
        ext.pm_patient_ids(tmp_path / "b.csv")


def test_plan_splits_into_batches_and_never_overwrites(tmp_path):
    ledger = ext.plan(tmp_path / "runs", "clin1", [f"P{i}" for i in range(7)], batch_size=3, segments=["S00", "S01"])
    assert [b["batch_id"] for b in ledger["batches"]] == ["b0001", "b0002", "b0003"]
    assert [len(b["ids"]) for b in ledger["batches"]] == [3, 3, 1] and ledger["segments"] == ["S00", "S01"]
    assert all(b["status"] == "pending" for b in ledger["batches"])
    with pytest.raises(ext.ToolError, match="exists"):
        ext.plan(tmp_path / "runs", "clin1", ["P1"], batch_size=3)
    for bad in ({"batch_size": 0}, {"batch_size": 501}, {"segments": ["S10"]}, {"limit": 0}):
        with pytest.raises(ext.ToolError):
            ext.plan(tmp_path / "runs", "clin2", ["P1"], **{"batch_size": 3, **bad})
    with pytest.raises(ext.ToolError):
        ext.plan(tmp_path / "runs", "bad run", ["P1"], batch_size=3)


def test_plan_limit_takes_a_pilot_slice(tmp_path):
    ledger = ext.plan(tmp_path / "runs", "pilot", [f"P{i}" for i in range(10)], batch_size=50, limit=4)
    assert ledger["batches"][0]["ids"] == ["P0", "P1", "P2", "P3"] and len(ledger["batches"]) == 1


# ---------- send
def _reply(status="ok", error_code=None):
    def make(sqs):
        cmd = decode_command(sqs.sent[-1][1])
        bid = cmd.params["batch_id"]
        arts = tuple(Artifact(f"migration/Oregon/sync/{cmd.run_id}/batches/{bid}/ehr/{q}.csv.gz", "ab" * 32, 10, 3)
                     for q in ("EHR_S00_patient_scope", "EHR_S01_problems")) if status == "ok" else ()
        return encode(Result(cmd.command_id, cmd.run_id, "extract_ehr", status, {"EHR_S01_problems": 3} if arts else {},
                             arts, error_code=error_code, finished_at="2026-12-02T03:00:00Z"))
    return make


def test_send_runs_batches_in_order_and_records_results(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1", "P2", "P3"], batch_size=2)
    sqs = FakeSqs([[_reply()], [_reply()]])
    summary = ext.send(sqs, "cmd", "res", runs, "clin1", wait_s=600, clock=_ticks())
    cmds = [decode_command(body) for _, body in sqs.sent]
    assert [c.kind for c in cmds] == ["extract_ehr", "extract_ehr"] and cmds[0].run_id == "clin1"
    assert cmds[0].params == {"batch_id": "b0001", "pm_patient_ids": ["P1", "P2"], "segments": list(ext.SEGMENTS)}
    ledger = ext.load(runs, "clin1")
    assert [b["status"] for b in ledger["batches"]] == ["done", "done"]
    assert ledger["batches"][0]["counts"] == {"EHR_S01_problems": 3} and len(ledger["batches"][0]["artifacts"]) == 2
    assert summary == {"done": 2, "failed": 0, "waiting": 0, "pending": 0}


def test_outside_window_stops_and_leaves_the_batch_pending(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1", "P2"], batch_size=1)
    sqs = FakeSqs([[_reply("failed", "OUTSIDE_WINDOW")]])
    with pytest.raises(ext.ToolError, match="OUTSIDE_WINDOW"):
        ext.send(sqs, "cmd", "res", runs, "clin1", wait_s=600, clock=_ticks())
    assert [b["status"] for b in ext.load(runs, "clin1")["batches"]] == ["pending", "pending"] and len(sqs.sent) == 1


def test_a_failed_batch_is_recorded_and_the_rest_continue(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1", "P2"], batch_size=1)
    sqs = FakeSqs([[_reply("failed", "EHR_EXTRACT_FAILED")], [_reply()]])
    summary = ext.send(sqs, "cmd", "res", runs, "clin1", wait_s=600, clock=_ticks())
    b = ext.load(runs, "clin1")["batches"]
    assert (b[0]["status"], b[0]["error_code"], b[1]["status"]) == ("failed", "EHR_EXTRACT_FAILED", "done")
    assert summary["failed"] == 1 and summary["done"] == 1


def test_timeout_marks_waiting_and_the_next_send_collects_it_first(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1", "P2"], batch_size=1)
    sqs = FakeSqs([])
    with pytest.raises(ext.ToolError, match="no result"):
        ext.send(sqs, "cmd", "res", runs, "clin1", wait_s=60, clock=_ticks(30))
    first = ext.load(runs, "clin1")["batches"][0]
    assert first["status"] == "waiting" and first["command_id"]
    late = encode(Result(first["command_id"], "clin1", "extract_ehr", "ok", {}, (), finished_at="t"))
    sqs.replies = [[late], [_reply()]]
    ext.send(sqs, "cmd", "res", runs, "clin1", wait_s=600, clock=_ticks())
    assert [b["status"] for b in ext.load(runs, "clin1")["batches"]] == ["done", "done"]
    assert len(sqs.sent) == 2                                     # the first batch was not sent twice


def test_retry_failed_resets_them_to_pending(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1"], batch_size=1)
    ext.send(FakeSqs([[_reply("failed", "EHR_EXTRACT_FAILED")]]), "c", "r", runs, "clin1", wait_s=600, clock=_ticks())
    assert ext.retry_failed(runs, "clin1") == 1
    assert ext.load(runs, "clin1")["batches"][0]["status"] == "pending"


def test_max_batches_limits_one_send(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1", "P2", "P3"], batch_size=1)
    ext.send(FakeSqs([[_reply()]]), "c", "r", runs, "clin1", wait_s=600, clock=_ticks(), max_batches=1)
    assert [b["status"] for b in ext.load(runs, "clin1")["batches"]] == ["done", "pending", "pending"]


# ---------- fetch
def test_fetch_downloads_verifies_and_skips_what_it_has(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1"], batch_size=1)
    data = gzip.compress(b"a,b\n1,2\n")
    key = "migration/Oregon/sync/clin1/batches/b0001/ehr/EHR_S01_problems.csv.gz"
    ledger = ext.load(runs, "clin1")
    ledger["batches"][0].update(status="done", artifacts=[{"s3_key": key, "sha256": hashlib.sha256(data).hexdigest(),
                                                           "size": len(data), "rows": 1}])
    ext.save(runs, ledger)
    s3 = FakeS3()
    s3.objects[key] = data
    out = tmp_path / "raw"
    assert ext.fetch(s3, "bucket", runs, "clin1", out) == (1, 0)
    assert (out / "b0001" / "EHR_S01_problems.csv.gz").read_bytes() == data
    assert ext.fetch(s3, "bucket", runs, "clin1", out) == (0, 1)           # already there and verified


def test_fetch_refuses_a_file_whose_checksum_differs(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1"], batch_size=1)
    key = "migration/Oregon/sync/clin1/batches/b0001/ehr/EHR_S01_problems.csv.gz"
    ledger = ext.load(runs, "clin1")
    ledger["batches"][0].update(status="done", artifacts=[{"s3_key": key, "sha256": "0" * 64, "size": 3, "rows": 1}])
    ext.save(runs, ledger)
    s3 = FakeS3()
    s3.objects[key] = b"abc"
    with pytest.raises(ext.ToolError, match="checksum"):
        ext.fetch(s3, "bucket", runs, "clin1", tmp_path / "raw")
    assert not list((tmp_path / "raw").rglob("*.gz"))


# ---------- output hygiene
def test_status_lines_never_show_patient_ids(tmp_path):
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["SECRET1", "SECRET2"], batch_size=1)
    text = "\n".join(ext.status_lines(ext.load(runs, "clin1")))
    assert "SECRET" not in text and "2 batches" in text
    assert "SECRET" in json.dumps(ext.load(runs, "clin1"))               # the ids live only in the local ledger


def test_command_ids_are_unique_across_runs_sent_in_the_same_second(tmp_path):
    runs = tmp_path / "runs"
    sqs = FakeSqs([[_reply()], [_reply()]])
    for run in ("runa", "runb"):
        ext.plan(runs, run, ["P1"], batch_size=1)
        ext.send(sqs, "c", "r", runs, run, wait_s=600, clock=_ticks())
    ids = [decode_command(body).command_id for _, body in sqs.sent]
    assert len(set(ids)) == 2 and all(keys.is_id(i) for i in ids)


def test_fetch_turns_access_denied_into_a_plain_stop(tmp_path):
    from botocore.exceptions import ClientError

    class Denied(FakeS3):
        def get_object(self, **_kw):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject")
    runs = tmp_path / "runs"
    ext.plan(runs, "clin1", ["P1"], batch_size=1)
    ledger = ext.load(runs, "clin1")
    ledger["batches"][0].update(status="done", artifacts=[{"s3_key": "k/EHR_S01.csv.gz", "sha256": "0" * 64, "size": 1, "rows": 1}])
    ext.save(runs, ledger)
    with pytest.raises(ext.ToolError, match="AccessDenied.*OperatorReadClientFolder"):
        ext.fetch(Denied(), "bucket", runs, "clin1", tmp_path / "raw")


def test_plan_takes_the_s09_document_list_only_when_asked(tmp_path):
    assert ext.plan(tmp_path / "runs", "a1", ["P1"])["segments"] == list(ext.SEGMENTS)       # default: clinical only
    assert "S09" not in ext.SEGMENTS
    assert ext.plan(tmp_path / "runs", "a2", ["P1"], segments=["S09"])["segments"] == ["S09"]


def test_cli_plan_passes_segments(tmp_path):
    ids = tmp_path / "ids.csv"
    ids.write_text("pm_id\nP1\nP2\n", encoding="utf-8")
    assert ext.main(["plan", "--run-id", "s09a", "--runs", str(tmp_path / "runs"), "--ids-file", str(ids),
                     "--segments", "S09"]) == 0
    assert ext.load(tmp_path / "runs", "s09a")["segments"] == ["S09"]


def test_a_failed_batch_keeps_and_shows_the_database_error_codes():
    batch = {"batch_id": "b0001", "status": "waiting", "error_code": "", "counts": {}, "artifacts": [], "finished_at": ""}
    ext._record(batch, Result("c1", "r1", "extract_ehr", "failed", {}, (), error_code="QUERY_FAILED", finished_at="t",
                              data={"failed_queries": ["EHR_S09_documents_index"], "error_codes": ["ORA_00904"]}))
    assert batch["status"] == "failed" and batch["error_detail"] == "EHR_S09_documents_index ORA_00904"
    ledger = {"run_id": "r1", "kind": "extract_ehr", "segments": ["S09"], "patients": 1, "batches": [batch]}
    assert "  b0001: failed QUERY_FAILED (EHR_S09_documents_index ORA_00904)" in ext.status_lines(ledger)
