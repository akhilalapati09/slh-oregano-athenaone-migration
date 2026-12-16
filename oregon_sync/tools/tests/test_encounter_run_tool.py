"""Operator command for the agent's encounter run: what is sent, and that the full run needs --all. No AWS."""
from __future__ import annotations

import gzip
import io

import pytest
from botocore.exceptions import ClientError

from oregon_sync.common import keys
from oregon_sync.tools import encounter_run_tool as t
from oregon_sync.tools.query_pack_tool import ToolError


def _csv(tmp_path, text):
    path = tmp_path / "chosen.csv"
    path.write_text(text, encoding="utf-8")
    return path


def test_chosen_documents_are_grouped_by_patient(tmp_path):
    path = _csv(tmp_path, "pm_id,document_id\nTP-1,11\nTP-2,21\nTP-1,12\nTP-1,11\n")
    assert t.start_params(path, False, 25) == {"action": "start", "batch_size": 25, "documents": {"TP-1": ["11", "12"], "TP-2": ["21"]}}


def test_full_run_is_only_sent_with_all():
    assert t.start_params(None, True, 25) == {"action": "start", "batch_size": 25, "scope": "all"}
    with pytest.raises(ToolError):
        t.start_params(None, False, 25)


def test_both_scopes_or_an_empty_list_are_refused(tmp_path):
    with pytest.raises(ToolError):
        t.start_params(_csv(tmp_path, "pm_id,document_id\nTP-1,11\n"), True, 25)
    with pytest.raises(ToolError):
        t.start_params(_csv(tmp_path, "pm_id,document_id\n"), False, 25)


def test_status_lines_show_progress_and_failed_batches():
    lines = t.status_lines({"run_id": "r1", "state": "paused", "reason": "TOO_MANY_FAILURES", "patients": 50, "batches": 2,
                            "batches_done": 1, "batches_failed": 1, "failed": [{"batch_id": "b00002", "code": "X"}],
                            "counts": {"notes": 7, "pdf": 6}})
    assert lines == ["r1: paused (TOO_MANY_FAILURES) - batches 1 of 2 done, 1 failed, 50 patients", "  notes 7, pdf 6",
                     "  b00002: X"]
    assert t.status_lines({"state": "none"}) == ["no encounter run on the agent"]


class S3:
    """get_object only: the operator's AWS user may not list the bucket; a missing key answers AccessDenied, as S3 then does."""

    def __init__(self, files):
        self.files = files

    def get_object(self, Bucket, Key):
        if Key not in self.files:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        return {"Body": io.BytesIO(self.files[Key])}


def _run_files():
    def key(batch, source, name):
        return keys.part_key("acme", "r1", batch, source, name)
    report = gzip.compress(b"pm_id,status\nTP-1,JSON\nTP-1,JSON\nTP-2,FAILED\n")
    return {key("run", "control", "encounter_status.json"): b'{"batches": 2}',
            key("b00001", "encounters", "encounter_report.csv.gz"): report,
            key("b00001", "encounters", "visit_notes_report.csv.gz"): b"v", key("b00001", "note_text", "documents.csv.gz"): b"d",
            key("b00001", "encounters", "TP-1_encounters.json"): b"{}"}


def test_fetch_reads_files_by_name_and_counts_unfinished_batches(tmp_path):
    assert t.fetch(S3(_run_files()), "bucket", "acme", "r1", tmp_path) == (4, 1)
    assert sorted(p.name for p in (tmp_path / "b00001").iterdir()) == [
        "TP-1_encounters.json", "documents.csv.gz", "encounter_report.csv.gz", "visit_notes_report.csv.gz"]


def test_fetch_stops_when_a_reported_json_is_missing(tmp_path):
    files = _run_files()
    files.pop(keys.part_key("acme", "r1", "b00001", "encounters", "TP-1_encounters.json"))
    with pytest.raises(ClientError):
        t.fetch(S3(files), "bucket", "acme", "r1", tmp_path)
