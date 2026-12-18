"""Unit tests for oregon_sync/tools/query_console_core.py - the logic behind the query console window (no Tk, no AWS).
Synthetic SQL only.
   py -m pytest oregon_sync/tools/tests/test_query_console_core.py -q"""
from __future__ import annotations

import gzip
import json
from datetime import date

import pytest
from botocore.exceptions import ClientError

from oregon_sync.common.protocol import Result
from oregon_sync.tools import query_console_core as core
from oregon_sync.tools import query_pack_tool as tool
from oregon_sync.tools.tests.test_query_pack_tool import (
    KEY,
    FakeS3,
    FakeSqs,
    _queries,
    _result_for_sent,
)


# ---------- query files and checks
def test_query_files_lists_both_folders_with_their_ids(tmp_path):
    root = _queries(tmp_path / "q")
    files = core.query_files(root)
    assert [(f.folder, f.path.name, f.ids, f.error) for f in files] == [
        ("4_ehr_audit", "EHR_A0_access_check.sql", ("A0",), ""),
        ("4_ehr_audit", "EHR_A12_appointments.sql", ("A12A", "A12B"), ""),
        ("5_ehr_reports", "Q5_term_values.sql", ("Q5",), "")]


def test_a_bad_file_is_reported_not_raised(tmp_path):
    root = _queries(tmp_path / "q")
    (root / "5_ehr_reports" / "Q6_bad.sql").write_text("DELETE FROM ML.PERSON;", encoding="utf-8")
    bad = next(f for f in core.query_files(root) if f.path.name == "Q6_bad.sql")
    assert bad.ids == ("Q6",) and "QUERY_NOT_READ_ONLY" in bad.error


def test_check_text_passes_one_select_per_id():
    checks = core.check_text("EHR_A12_appointments.sql", "SELECT 1 AS n FROM DUAL;\nSELECT 2 AS n FROM DUAL;")
    assert [(c.id, c.ok) for c in checks] == [("A12A", True), ("A12B", True)]


@pytest.mark.parametrize("text, code", [("UPDATE ML.PERSON SET X = 1;", "QUERY_NOT_READ_ONLY"),
                                        ("-- only a comment\n", "EMPTY"),
                                        ("SELECT * FROM ML.PERSON WHERE PID = :pid;", "QUERY_NOT_READ_ONLY")])
def test_check_text_refuses(text, code):
    checks = core.check_text("Q6_x.sql", text)
    assert not all(c.ok for c in checks) and code in checks[0].message


def test_check_text_refuses_a_bad_file_name():
    assert not core.check_text("notes.sql", "SELECT 1 AS n FROM DUAL;")[0].ok


# ---------- what changed since the last local pack
def test_pending_changes_against_the_newest_pack(tmp_path):
    root = _queries(tmp_path / "q")
    assert core.pending_changes(root, tmp_path / "packs") == {"A0": "added", "A12A": "added", "A12B": "added",
                                                              "Q5": "added"}
    tool.build(root, tmp_path / "packs", "20261127.1", KEY)
    assert core.pending_changes(root, tmp_path / "packs") == {}
    (root / "5_ehr_reports" / "Q5_term_values.sql").write_text("SELECT 2 AS n FROM DUAL;", encoding="utf-8")
    (root / "4_ehr_audit" / "EHR_A0_access_check.sql").unlink()
    assert core.pending_changes(root, tmp_path / "packs") == {"Q5": "changed", "A0": "removed"}


# ---------- packs and versions
def test_next_version_counts_up_within_the_day():
    today = date(2026, 11, 27)
    assert core.next_version([], today) == "20261127.1"
    assert core.next_version(["20261127.1", "20261127.3", "20261126.9"], today) == "20261127.4"
    assert core.next_version(["20261126.2"], today) == "20261127.1"


def test_local_packs_newest_first_with_daytime_ids(tmp_path):
    root = _queries(tmp_path / "q")
    tool.build(root, tmp_path / "packs", "20261127.1", KEY, daytime={"A0"}, now="2026-11-27T10:00:00Z")
    tool.build(root, tmp_path / "packs", "20261127.2", KEY, daytime={"A12"}, now="2026-11-27T11:00:00Z")
    (tmp_path / "packs" / "junk").mkdir()
    packs = core.local_packs(tmp_path / "packs")
    assert [(p.version, p.count, p.daytime) for p in packs] == [("20261127.2", 4, ("A12A", "A12B")),
                                                                 ("20261127.1", 4, ("A0",))]
    assert packs[0].queries[0].id == "A0" and packs[0].created_at == "2026-11-27T11:00:00Z"


class ListingS3(FakeS3):
    def __init__(self, denied=False):
        super().__init__()
        self.denied = denied

    def list_objects_v2(self, Bucket, Prefix, Delimiter, **kw):
        if self.denied:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectsV2")
        tops = sorted({Prefix + k[len(Prefix):].split("/")[0] + "/" for k in self.objects if k.startswith(Prefix)})
        return {"CommonPrefixes": [{"Prefix": p} for p in tops], "IsTruncated": False}


def test_published_versions_needs_the_manifest(tmp_path):
    s3 = ListingS3()
    s3.objects["c/query-packs/20261127.1/manifest.json"] = b"{}"
    s3.objects["c/query-packs/20261127.2/A0.sql"] = b"half published"
    assert core.published_versions(s3, "b", "c") == {"20261127.1"}
    assert core.published_versions(ListingS3(denied=True), "b", "c") is None


# ---------- saving and new queries
def test_save_query_writes_only_inside_the_query_folders(tmp_path):
    root = _queries(tmp_path / "q")
    target = root / "5_ehr_reports" / "Q5_term_values.sql"
    core.save_query(root, target, "SELECT 9 AS n FROM DUAL;\n")
    assert target.read_text(encoding="utf-8") == "SELECT 9 AS n FROM DUAL;\n"
    for bad in (tmp_path / "elsewhere.sql", root / "5_ehr_reports" / "x.txt", root / "5_ehr_reports" / ".." / ".." / "y.sql"):
        with pytest.raises(core.ConsoleError):
            core.save_query(root, bad, "SELECT 1 FROM DUAL;")


def test_new_report_takes_the_next_free_id(tmp_path):
    root = _queries(tmp_path / "q")
    assert core.next_report_id(root) == "Q6"
    path = core.new_report(root, "Q6", "Visit Counts by year")
    assert path.name == "Q6_visit_counts_by_year.sql" and "SELECT" in path.read_text(encoding="utf-8")
    assert core.next_report_id(root) == "Q7"
    with pytest.raises(core.ConsoleError, match="Q6"):
        core.new_report(root, "Q6", "again")
    with pytest.raises(core.ConsoleError):
        core.new_report(root, "Q 7", "bad id")


# ---------- results and history
def test_result_files_newest_first(tmp_path):
    (tmp_path / "20261126").mkdir()
    (tmp_path / "20261127").mkdir()
    old = tmp_path / "20261126" / "Q5_a.csv"
    new = tmp_path / "20261127" / "Q5_b.csv"
    old.write_text("n\n1\n", encoding="utf-8")
    new.write_text("n\n1\n2\n", encoding="utf-8")
    (tmp_path / "20261127" / "notes.txt").write_text("x", encoding="utf-8")
    files = core.result_files(tmp_path)
    assert [f.path for f in files] == [new, old] and files[0].day == "20261127"
    assert core.data_rows(new) == 2 and core.result_files(tmp_path / "missing") == []


def test_history_appends_and_reads_back(tmp_path):
    log = core.History(tmp_path / "h.jsonl")
    log.add(kind="run_report", target="Q5", status="ok", detail="Q5_x.csv")
    log.add(kind="publish", target="20261127.2", status="failed", detail="AccessDenied")
    rows = log.read()
    assert [(r["kind"], r["status"]) for r in rows] == [("publish", "failed"), ("run_report", "ok")]
    assert all("at" in r for r in rows)
    (tmp_path / "h.jsonl").write_text("not json\n" + json.dumps({"kind": "x"}) + "\n", encoding="utf-8")
    assert [r["kind"] for r in log.read()] == ["x"]


def test_settings_round_trip_and_defaults(tmp_path):
    path = tmp_path / "console.json"
    assert core.load_settings(path)["profile"] == core.DEFAULT_PROFILE
    core.save_settings(path, {"profile": "p", "bucket": "slh-rpa"})
    assert core.load_settings(path) == {**core.DEFAULT_SETTINGS, "profile": "p", "bucket": "slh-rpa"}


# ---------- the AWS facade
def test_facade_runs_a_report_through_the_tool(tmp_path):
    sqs = FakeSqs([[_result_for_sent()]])
    s3 = FakeS3()
    s3.objects["migration/Oregon/sync/reports/p/Q5/x.csv.gz"] = gzip.compress(b"n\n1\n")
    aws = core.ConsoleAws(s3, sqs, bucket="b", clock=iter(range(0, 10_000, 20)).__next__)
    path = aws.run_report("20261127.1", "Q5", tmp_path, wait_s=60)
    assert path.read_bytes() == b"n\n1\n" and sqs.sent[0][0] == tool.DEFAULTS["command_queue_url"]


def test_facade_saves_a_patient_level_report_only_in_the_patient_data_folder(tmp_path):
    key = "migration/Oregon/sync/extracts/p/L2/x.csv.gz"
    sqs = FakeSqs([[_result_for_sent(key=key)]])
    s3 = FakeS3()
    s3.objects[key] = gzip.compress(b"pm,mrn\n1,2\n")
    aws = core.ConsoleAws(s3, sqs, bucket="b", clock=iter(range(0, 10_000, 20)).__next__,
                          phi_results=tmp_path / "oregon_work" / "query_results")
    path = aws.run_report("20261218.2", "L2", tmp_path / "results", wait_s=60)
    assert path.parent.parent == tmp_path / "oregon_work" / "query_results" and path.read_bytes() == b"pm,mrn\n1,2\n"
    assert not (tmp_path / "results").exists()


def test_facade_patient_data_folder_defaults_to_oregon_work():
    assert core.ConsoleAws(None, None, "b").phi_results == tool.DEFAULT_PHI_RESULTS


# ---------- agent update ("restart with the latest bundle")
def test_latest_release_is_the_highest_version_whose_release_json_is_in_s3():
    s3 = ListingS3()
    for v in ("2.4.0", "2.10.0", "2.5.0"):
        s3.objects[f"c/query-packs/agent-releases/{v}/release.json"] = b"{}"
    s3.objects["c/query-packs/agent-releases/2.11.0/agent.zip"] = b"half published"     # no release.json: not visible
    assert core.latest_release(s3, "b", "c") == "2.10.0"
    assert core.latest_release(ListingS3(), "b", "c") is None
    assert core.latest_release(ListingS3(denied=True), "b", "c") is None


def test_update_agent_sends_update_then_waits_for_the_new_version(monkeypatch):
    calls = []
    ok = Result("u1", "agent", "update_agent", "ok", {"pip_ran": 0}, data={"old_version": "2.5.0", "new_version": "2.6.0"},
                finished_at="2026-12-04T20:00:00Z")
    monkeypatch.setattr(core.release_tool, "update", lambda sqs, c, r, v, wait_s, **k: calls.append(("update", v)) or ok)
    back = Result("p1", "agent", "ping", "ok", {}, data={"agent_version": "2.6.0"}, finished_at="2026-12-04T20:01:00Z")
    monkeypatch.setattr(core.release_tool, "wait_for_release", lambda sqs, c, r, v, **k: calls.append(("wait", v)) or back)
    aws = core.ConsoleAws(None, object(), "b", "c")
    assert aws.update_agent("2.6.0") == ["agent updated 2.5.0 -> 2.6.0 (pip: no)", "agent restarted: running 2.6.0"]
    assert calls == [("update", "2.6.0"), ("wait", "2.6.0")]


def test_a_refused_update_does_not_wait(monkeypatch):
    refused = Result("u1", "agent", "update_agent", "failed", {}, error_code="VERSION_NOT_NEWER",
                     finished_at="2026-12-04T20:00:00Z")
    monkeypatch.setattr(core.release_tool, "update", lambda *a, **k: refused)
    monkeypatch.setattr(core.release_tool, "wait_for_release", lambda *a, **k: pytest.fail("must not wait"))
    assert core.ConsoleAws(None, object(), "b", "c").update_agent("2.5.0") == ["update REFUSED: VERSION_NOT_NEWER"]


def test_newest_built_release_is_the_highest_local_folder_with_a_release_json(tmp_path):
    for v in ("2.5.0", "2.6.0", "2.10.0"):
        (tmp_path / v).mkdir()
    for v in ("2.5.0", "2.6.0"):
        (tmp_path / v / "release.json").write_text("{}", encoding="utf-8")
    (tmp_path / "junk").mkdir()
    assert core.newest_built_release(tmp_path) == "2.6.0"            # 2.10.0 has no release.json: not built
    assert core.newest_built_release(tmp_path / "missing") is None


def test_publish_release_uploads_the_built_release(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(core.release_tool, "publish", lambda s3, bucket, client, d: calls.append((bucket, client, d.name))
                        or ["k1", "k2", "k3"])
    assert core.ConsoleAws(object(), None, "b", "c").publish_release(tmp_path / "2.6.0") == ["published 2.6.0 (3 files)"]
    assert calls == [("b", "c", "2.6.0")]
