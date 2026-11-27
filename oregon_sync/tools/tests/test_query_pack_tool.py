"""Unit tests for oregon_sync/tools/query_pack_tool.py: build + sign a pack from SQL folders, publish it to (fake) S3, send a
run_report command and fetch its CSV through (fake) SQS / S3. Synthetic SQL only; nothing touches AWS.
   py -m pytest oregon_sync/tools/tests/test_query_pack_tool.py -q"""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from oregon_sync.agent.query_packs import PackStore
from oregon_sync.common import query_pack as qp
from oregon_sync.common.protocol import Artifact, Result, decode_command, encode
from oregon_sync.tools import query_pack_tool as tool

KEY = bytes(range(32))
CLIENT, BUCKET = "migration/Oregon", "bucket"


def _queries(root: Path) -> Path:
    audit, reports = root / "4_ehr_audit", root / "5_ehr_reports"
    audit.mkdir(parents=True); reports.mkdir()
    (audit / "EHR_A0_access_check.sql").write_text("-- A0\nSELECT COUNT(*) AS n FROM ML.PERSON;\n", encoding="utf-8")
    (audit / "EHR_A12_appointments.sql").write_text(
        "-- A\nSELECT COUNT(*) AS n FROM ML.APPT;\n-- B\nSELECT 'a;b' AS x, COUNT(*) AS n FROM ML.APPT GROUP BY 1;\n",
        encoding="utf-8")
    (reports / "Q5_term_values.sql").write_text("/* Q5 */ SELECT /*+ MATERIALIZE */ 1 AS n FROM DUAL;\n", encoding="utf-8")
    return root


def _key_file(tmp_path: Path) -> Path:
    path = tmp_path / "pack.key"
    path.write_text(KEY.hex(), encoding="ascii")
    return path


# ---------- build
def test_collect_names_reports_and_audits(tmp_path):
    found = tool.collect(_queries(tmp_path / "q"))
    assert [(c.id, c.origin) for c in found] == [
        ("A0", "4_ehr_audit/EHR_A0_access_check.sql#1"), ("A12A", "4_ehr_audit/EHR_A12_appointments.sql#1"),
        ("A12B", "4_ehr_audit/EHR_A12_appointments.sql#2"), ("Q5", "5_ehr_reports/Q5_term_values.sql#1")]
    assert found[2].sql.startswith("SELECT 'a;b'")


def test_collect_refuses_a_write_statement(tmp_path):
    root = _queries(tmp_path / "q")
    (root / "5_ehr_reports" / "Q6_bad.sql").write_text("DELETE FROM ML.PERSON;", encoding="utf-8")
    with pytest.raises(qp.PackError) as err:
        tool.collect(root)
    assert err.value.code == "QUERY_NOT_READ_ONLY"


def test_build_writes_a_pack_the_agent_accepts(tmp_path):
    out = tool.build(_queries(tmp_path / "q"), tmp_path / "packs", "20261127.1", KEY, daytime={"A0"},
                     now="2026-11-27T10:00:00Z")
    manifest = qp.parse_manifest((out / "manifest.json").read_bytes())
    assert qp.verify(KEY, (out / "manifest.json").read_bytes(), (out / "manifest.sig").read_text(encoding="ascii"))
    assert {q.id: q.after_hours for q in manifest.queries} == {"A0": False, "A12A": True, "A12B": True, "Q5": True}
    assert all(q.max_rows == qp.DEFAULT_MAX_ROWS for q in manifest.queries)
    s3 = FakeS3()
    for f in out.iterdir():
        s3.objects[f"{CLIENT}/query-packs/20261127.1/{f.name}"] = f.read_bytes()
    sql, query = PackStore(s3, BUCKET, CLIENT, tmp_path / "cache", KEY).query("20261127.1", "A12B")
    assert sql == "SELECT 'a;b' AS x, COUNT(*) AS n FROM ML.APPT GROUP BY 1" and query.id == "A12B"


def test_daytime_file_code_covers_all_its_statements(tmp_path):
    out = tool.build(_queries(tmp_path / "q"), tmp_path / "packs", "20261127.1", KEY, daytime={"A12"})
    manifest = qp.parse_manifest((out / "manifest.json").read_bytes())
    assert {q.id: q.after_hours for q in manifest.queries} == {"A0": True, "A12A": False, "A12B": False, "Q5": True}


def test_build_refuses_an_existing_version_and_unknown_daytime_ids(tmp_path):
    root = _queries(tmp_path / "q")
    tool.build(root, tmp_path / "packs", "20261127.1", KEY)
    with pytest.raises(tool.ToolError, match="exists"):
        tool.build(root, tmp_path / "packs", "20261127.1", KEY)
    with pytest.raises(tool.ToolError, match="Z9"):
        tool.build(root, tmp_path / "packs", "20261127.2", KEY, daytime={"Z9"})
    with pytest.raises(tool.ToolError):
        tool.build(root, tmp_path / "packs", "bad", KEY)


def test_changes_lists_added_changed_removed(tmp_path):
    root = _queries(tmp_path / "q")
    old = tool.build(root, tmp_path / "packs", "20261127.1", KEY)
    (root / "5_ehr_reports" / "Q5_term_values.sql").write_text("SELECT 2 AS n FROM DUAL;", encoding="utf-8")
    (root / "4_ehr_audit" / "EHR_A0_access_check.sql").unlink()
    (root / "5_ehr_reports" / "E1_rows.sql").write_text("SELECT 3 AS n FROM DUAL;", encoding="utf-8")
    new = tool.build(root, tmp_path / "packs", "20261127.2", KEY)
    assert tool.changes(old, new) == ["added   E1  5_ehr_reports/E1_rows.sql#1", "changed Q5  5_ehr_reports/Q5_term_values.sql#1",
                                      "removed A0  4_ehr_audit/EHR_A0_access_check.sql#1"]
    assert tool.previous_pack(tmp_path / "packs", "20261127.2") == old


def test_make_key_writes_once(tmp_path):
    path = tmp_path / "k" / "pack.key"
    tool.make_key(path)
    assert len(qp.parse_key(path.read_text(encoding="ascii").strip())) == 32
    with pytest.raises(tool.ToolError):
        tool.make_key(path)


def test_read_key_file(tmp_path):
    assert tool.read_key(_key_file(tmp_path)) == KEY
    with pytest.raises(tool.ToolError):
        tool.read_key(tmp_path / "missing.key")


# ---------- publish
class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []

    def head_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {}

    def put_object(self, Bucket, Key, Body, **kw):  # noqa: N803
        self.puts.append(Key)
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


def test_publish_uploads_sql_first_and_manifest_last(tmp_path):
    out = tool.build(_queries(tmp_path / "q"), tmp_path / "packs", "20261127.1", KEY)
    s3 = FakeS3()
    tool.publish(s3, BUCKET, CLIENT, out)
    prefix = f"{CLIENT}/query-packs/20261127.1/"
    assert s3.puts[-1] == prefix + "manifest.json" and s3.puts[-2] == prefix + "manifest.sig"
    assert sorted(s3.puts[:-2]) == [prefix + f for f in ("A0.sql", "A12A.sql", "A12B.sql", "Q5.sql")]


def test_publish_never_overwrites_a_published_version(tmp_path):
    out = tool.build(_queries(tmp_path / "q"), tmp_path / "packs", "20261127.1", KEY)
    s3 = FakeS3()
    s3.objects[f"{CLIENT}/query-packs/20261127.1/manifest.json"] = b"{}"
    with pytest.raises(tool.ToolError, match="already published"):
        tool.publish(s3, BUCKET, CLIENT, out)
    assert s3.puts == []


# ---------- run a report
class FakeSqs:
    def __init__(self, replies):
        self.sent: list[tuple[str, str]] = []
        self.replies = list(replies)      # lists of message bodies returned by successive receive calls
        self.deleted: list[str] = []
        self.released: list[str] = []

    def send_message(self, QueueUrl, MessageBody):  # noqa: N803
        self.sent.append((QueueUrl, MessageBody))

    def receive_message(self, QueueUrl, **kw):  # noqa: N803
        bodies = self.replies.pop(0) if self.replies else []
        return {"Messages": [{"Body": b if isinstance(b, str) else b(self), "ReceiptHandle": f"r{i}-{len(self.sent)}"}
                             for i, b in enumerate(bodies)]}

    def delete_message(self, QueueUrl, ReceiptHandle):  # noqa: N803
        self.deleted.append(ReceiptHandle)

    def change_message_visibility(self, QueueUrl, ReceiptHandle, VisibilityTimeout):  # noqa: N803
        assert VisibilityTimeout == 0
        self.released.append(ReceiptHandle)


def _result_for_sent(status="ok", error_code=None, key="migration/Oregon/sync/reports/p/Q5/x.csv.gz"):
    def make(sqs):
        cmd = decode_command(sqs.sent[-1][1])
        arts = (Artifact(key, "ab" * 32, 10, 2),) if status == "ok" else ()
        return encode(Result(cmd.command_id, cmd.run_id, "run_report", status, {"rows": 2} if status == "ok" else {},
                             arts, data={}, error_code=error_code, finished_at="2026-11-27T10:00:00Z"))
    return make


def test_run_report_sends_command_waits_and_saves_csv(tmp_path):
    other = encode(Result("someone-else", "run1", "ping", "ok", {}, finished_at="t"))
    sqs = FakeSqs([[], [other, _result_for_sent()]])
    s3 = FakeS3()
    s3.objects["migration/Oregon/sync/reports/p/Q5/x.csv.gz"] = gzip.compress(b"n\n1\n2\n")
    path = tool.run_report(sqs, s3, BUCKET, "cmd-url", "res-url", "20261127.1", "Q5", tmp_path / "out",
                           wait_s=60, clock=iter(range(0, 1000, 20)).__next__, stamp="20261127_100000")
    url, body = sqs.sent[0]
    cmd = decode_command(body)
    assert url == "cmd-url" and cmd.kind == "run_report" and cmd.params == {"pack": "20261127.1", "report": "Q5"}
    assert cmd.run_id == "reports" and cmd.command_id.startswith("rpt-Q5-")
    assert path == tmp_path / "out" / "Q5_20261127_100000.csv" and path.read_bytes() == b"n\n1\n2\n"
    assert sqs.deleted == ["r1-1"] and sqs.released == ["r0-1"]          # the other result is left for its owner


def test_run_report_failure_reports_the_code(tmp_path):
    sqs = FakeSqs([[_result_for_sent("failed", "OUTSIDE_WINDOW")]])
    with pytest.raises(tool.ToolError, match="OUTSIDE_WINDOW"):
        tool.run_report(sqs, FakeS3(), BUCKET, "c", "r", "20261127.1", "Q5", tmp_path, wait_s=60,
                        clock=iter(range(0, 1000, 20)).__next__)


def test_run_report_times_out(tmp_path):
    sqs = FakeSqs([])
    with pytest.raises(tool.ToolError, match="no result"):
        tool.run_report(sqs, FakeS3(), BUCKET, "c", "r", "20261127.1", "Q5", tmp_path, wait_s=60,
                        clock=iter(range(0, 1000, 30)).__next__)


def test_run_report_refuses_bad_names(tmp_path):
    with pytest.raises(tool.ToolError):
        tool.run_report(FakeSqs([]), FakeS3(), BUCKET, "c", "r", "x", "Q5", tmp_path, wait_s=1)


def test_cli_build_prints_changes_and_never_the_key(tmp_path, capsys):
    root = _queries(tmp_path / "q")
    key = _key_file(tmp_path)
    assert tool.main(["build", "--version", "20261127.1", "--queries", str(root), "--out", str(tmp_path / "p"),
                      "--key-file", str(key), "--daytime", "A0"]) == 0
    out = capsys.readouterr().out
    assert "4 queries" in out and KEY.hex() not in out
    data = json.loads((tmp_path / "p" / "20261127.1" / "manifest.json").read_text(encoding="ascii"))
    assert data["pack"] == "20261127.1"


# ---------- health (ping)
def _ping_reply(status="ok", counts=None, data=None):
    def make(sqs):
        cmd = decode_command(sqs.sent[-1][1])
        return encode(Result(cmd.command_id, cmd.run_id, "ping", status, counts or {"agent_version": 1, "uptime_min": 5},
                             data=data or {}, finished_at="2026-11-27T10:00:00Z"))
    return make


def test_health_sends_ping_and_returns_the_report():
    sqs = FakeSqs([[_ping_reply(counts={"agent_version": 1, "uptime_min": 5, "ehr_ok": 1, "pm_ok": 1})]])
    report = tool.health(sqs, "cmd-url", "res-url", deep=True, wait_s=90, clock=iter(range(0, 1000, 20)).__next__,
                         stamp="20261127_100000")
    cmd = decode_command(sqs.sent[0][1])
    assert cmd.kind == "ping" and cmd.params == {"deep": True} and cmd.command_id == "health-20261127_100000"
    assert report.counts["ehr_ok"] == 1 and sqs.deleted == ["r0-1"]


def test_health_without_an_answer_says_not_running():
    with pytest.raises(tool.ToolError, match="no result"):
        tool.health(FakeSqs([]), "c", "r", wait_s=60, clock=iter(range(0, 1000, 30)).__next__)


def test_health_lines_are_plain():
    report = Result("h", "checks", "ping", "partial", {"agent_version": 1, "uptime_min": 125, "free_gb": 40, "in_window": 0,
                    "pack_key": 1, "ehr_ok": 0, "pm_ok": 1}, data={"ehr_error": "EHR_SERVER_TIME_FAILED"}, finished_at="t")
    lines = tool.health_lines(report)
    assert lines[0] == "agent RUNNING (version 1, up 2h05m)"
    assert "EHR: FAILED EHR_SERVER_TIME_FAILED" in lines and "PM: ok" in lines and "query pack key: set" in lines
    assert "inside the night window: no" in lines and "free disk: 40 GB" in lines
