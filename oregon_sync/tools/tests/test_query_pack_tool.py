"""Unit tests for oregon_sync/tools/query_pack_tool.py: build + sign a pack from SQL folders, publish it to (fake) S3, send a
run_report command and fetch its CSV through (fake) SQS / S3. Synthetic SQL only; nothing touches AWS.
   py -m pytest oregon_sync/tools/tests/test_query_pack_tool.py -q"""
from __future__ import annotations

import gzip
import io
import json
import re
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
    assert lines[:2] == ["agent RUNNING (up 2h05m)", "agent 1"]           # an agent before 2.0.0: integer in counts
    assert "EHR: FAILED EHR_SERVER_TIME_FAILED" in lines and "PM: ok" in lines and "query pack key: set" in lines
    assert "inside the night window: no" in lines and "free disk: 40 GB" in lines


def test_heavy_ids_are_marked_and_the_key_is_written_only_when_true(tmp_path):
    out = tool.build(_queries(tmp_path / "q"), tmp_path / "packs", "20261127.1", KEY, heavy={"A12", "Q5"})
    manifest = qp.parse_manifest((out / "manifest.json").read_bytes())
    assert {q.id: q.heavy for q in manifest.queries} == {"A0": False, "A12A": True, "A12B": True, "Q5": True}
    raw = json.loads((out / "manifest.json").read_bytes())
    assert [e.get("heavy") for e in raw["queries"] if e["id"] == "A0"] == [None]     # older agents still read it


def test_build_refuses_unknown_heavy_ids(tmp_path):
    with pytest.raises(tool.ToolError, match="Z9"):
        tool.build(_queries(tmp_path / "q"), tmp_path / "packs", "20261127.1", KEY, heavy={"Z9"})


def test_the_default_heavy_list_matches_the_agreed_reports():
    assert tool.DEFAULT_HEAVY == ("A2", "A3", "A5", "A7", "A8", "A10", "A11", "Q5", "Q12", "Q13", "Q14", "Q30")


def test_default_heavy_ids_keeps_the_agreed_reports_present_in_the_pack():
    present = ["A0", "A8A", "A8B", "A12A", "Q5", "Q13A", "Q13B", "Q14", "Q50"]
    assert tool.default_heavy_ids(present) == {"A8", "Q5", "Q13", "Q14"}   # file codes; Q50 is not Q5


def test_cli_build_marks_the_default_heavy_reports(tmp_path):
    out = tmp_path / "packs"
    assert tool.main(["build", "--version", "20261127.1", "--queries", str(_queries(tmp_path / "q")),
                      "--out", str(out), "--key-file", str(_key_file(tmp_path))]) == 0
    manifest = qp.parse_manifest((out / "20261127.1" / qp.MANIFEST).read_bytes())
    assert {q.id for q in manifest.queries if q.heavy} == {"Q5"}


@pytest.mark.parametrize("folder", ["root", "2.0.1"])
def test_health_lines_show_the_semantic_version_and_the_release_folder(folder):
    version = "2.0.0" if folder == "root" else folder
    report = Result("h", "checks", "ping", "ok", {"uptime_min": 5}, data={"agent_version": version, "release": folder},
                    finished_at="t")
    assert tool.health_lines(report)[:2] == ["agent RUNNING (up 0h05m)", f"agent {version} (release folder: {folder})"]


def test_collect_and_build_mark_pm_reports_with_their_source(tmp_path):
    root = _queries(tmp_path / "q")
    (root / "7_pm_reports").mkdir()
    (root / "7_pm_reports" / "P1_attached_files.sql").write_text(
        "-- A\nSELECT c.name AS column_name FROM sys.columns c;\n-- B\nSELECT COUNT(*) AS n FROM sys.objects;\n",
        encoding="utf-8")
    found = {c.id: c for c in tool.collect(root)}
    assert found["P1A"].source == found["P1B"].source == "pm" and found["Q5"].source == "ehr"
    assert found["P1B"].origin == "7_pm_reports/P1_attached_files.sql#2"
    out = tool.build(root, tmp_path / "packs", "20261204.1", KEY, daytime={"P1"}, now="2026-12-04T10:00:00Z")
    queries = {q.id: q for q in qp.parse_manifest((out / "manifest.json").read_bytes()).queries}
    assert queries["P1A"].source == "pm" and not queries["P1A"].after_hours and queries["A0"].source == "ehr"


# ---------- extracts: signed patient-level PM queries (run_extract, agent 3.0.0) ----------
EXTRACT_SQL = """/* header */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read
DECLARE @RecordCategory varchar(50) = 'Legacy Patient ID';  -- category
DECLARE @CutoffDate date = '2026-11-30';   -- cutoff
SELECT pp.PatientProfileId AS [Patient ID], @RecordCategory AS [Record Number Category 1]
  FROM dbo.PatientProfile pp
 WHERE pp.Created < DATEADD(day, 1, @CutoffDate) AND pp.Last <> '@NotAVariable'
 ORDER BY pp.PatientProfileId;
"""


def _with_extracts(root: Path) -> Path:
    folder = root / "1_pm_extract"
    folder.mkdir(parents=True)
    (folder / "PM_E01_demographicsmatch.sql").write_text(EXTRACT_SQL, encoding="utf-8")
    (folder / "PM_D01_appointment_debug_one_patient.sql").write_text(EXTRACT_SQL, encoding="utf-8")   # not allowed
    return root


def test_render_extract_inlines_declared_values_and_drops_session_settings():
    sql = tool.render_extract(EXTRACT_SQL)
    assert "DECLARE" not in sql and "SET NOCOUNT" not in sql and "ISOLATION" not in sql
    assert "CAST('Legacy Patient ID' AS varchar(50)) AS [Record Number Category 1]" in sql
    assert "DATEADD(day, 1, CAST('2026-11-30' AS date))" in sql
    assert "'@NotAVariable'" in sql                                   # text inside a string literal is left alone
    assert qp.check_read_only(sql)


def test_render_extract_refuses_an_undeclared_variable():
    with pytest.raises(tool.ToolError, match="undeclared"):
        tool.render_extract("SELECT @Missing AS x;")


def test_collect_takes_only_the_allowed_extracts_as_kind_extract(tmp_path):
    root = _with_extracts(_queries(tmp_path / "q"))
    found = {c.id: c for c in tool.collect(root)}
    assert found["PM_E01"].kind == "extract" and found["PM_E01"].source == "pm"
    assert found["PM_E01"].origin == "1_pm_extract/PM_E01_demographicsmatch.sql#1"
    assert "PM_D01" not in found and found["Q5"].kind == "report"


def test_build_marks_extracts_and_the_agent_store_returns_them(tmp_path):
    out = tool.build(_with_extracts(_queries(tmp_path / "q")), tmp_path / "packs", "20261211.10", KEY,
                     now="2026-12-11T10:00:00Z")
    raw = json.loads((out / "manifest.json").read_bytes())
    entries = {e["id"]: e for e in raw["queries"]}
    assert entries["PM_E01"]["kind"] == "extract" and entries["PM_E01"]["max_rows"] == qp.MAX_ROWS_LIMIT
    assert "kind" not in entries["Q5"]                         # written only for extracts: report entries stay as before
    q = qp.parse_manifest((out / "manifest.json").read_bytes()).query("PM_E01")
    assert q.kind == "extract" and q.source == "pm"


def _extract_result(status="ok", error_code=None, key="migration/Oregon/sync/extracts/p/PM_E01/x.csv.gz"):
    def make(sqs):
        cmd = decode_command(sqs.sent[-1][1])
        arts = (Artifact(key, "ab" * 32, 10, 2),) if status == "ok" else ()
        return encode(Result(cmd.command_id, cmd.run_id, "run_extract", status, {"rows": 2} if status == "ok" else {},
                             arts, data={}, error_code=error_code, finished_at="2026-12-11T10:00:00Z"))
    return make


def test_run_extract_sends_the_command_and_saves_the_file_outside_the_repo(tmp_path):
    sqs, s3 = FakeSqs([[_extract_result()]]), FakeS3()
    s3.objects["migration/Oregon/sync/extracts/p/PM_E01/x.csv.gz"] = gzip.compress(b"a,b\n1,2\n")
    path = tool.run_extract(sqs, s3, BUCKET, "cmd-url", "res-url", "20261211.10", "PM_E01", tmp_path / "work",
                            wait_s=60, clock=iter(range(0, 1000, 20)).__next__, stamp="20261211_100000")
    cmd = decode_command(sqs.sent[0][1])
    assert cmd.kind == "run_extract" and cmd.params == {"pack": "20261211.10", "report": "PM_E01"}
    assert cmd.run_id == "extracts" and cmd.command_id == "ext-PM_E01-20261211_100000"
    assert path == tmp_path / "work" / "PM_E01_20261211_100000.csv" and path.read_bytes() == b"a,b\n1,2\n"


def test_run_extract_refuses_an_output_folder_inside_the_repo(tmp_path):
    with pytest.raises(tool.ToolError, match="outside the repo"):
        tool.run_extract(FakeSqs([]), FakeS3(), BUCKET, "c", "r", "20261211.10", "PM_E01", tool.APP / "query_results",
                         wait_s=60, clock=iter(range(0, 1000, 20)).__next__)


def test_run_extract_failure_reports_the_code(tmp_path):
    sqs = FakeSqs([[_extract_result("failed", "QUERY_KIND_MISMATCH")]])
    with pytest.raises(tool.ToolError, match="QUERY_KIND_MISMATCH"):
        tool.run_extract(sqs, FakeS3(), BUCKET, "c", "r", "20261211.10", "PM_E01", tmp_path, wait_s=60,
                         clock=iter(range(0, 1000, 20)).__next__)


def test_all_appointments_extract_is_every_year_and_status_without_names_or_ssn():
    found = {c.id: c for c in tool.collect(tool.APP / "sql" / "oregon_migration_queries")}
    sql = found["PM_E05"].sql
    assert found["PM_E05"].kind == "extract" and found["PM_E05"].source == "pm"
    assert "a.ApptKind = 1" in sql and "@" not in sql
    assert not re.search(r"ApptStart|Canceled|Status\b", sql.split("\nWHERE ")[1].split("\nORDER BY ")[0])  # every year and status
    assert not re.search(r"pp\.(SSN|Last|First|Address1|Phone1|Email\w*)\b|a\.Notes", sql)    # minimum necessary


# ---------- patient-level reports (agent 3.7.0)
def _with_patient_level(root: Path) -> Path:
    folder = root / "8_ehr_patient_level"
    folder.mkdir()
    (folder / "L1_call_examples.sql").write_text("SELECT p.PATIENTID AS ehr_mrn FROM ML.PERSON p;\n", encoding="utf-8")
    return root


def test_collect_marks_the_patient_level_folder_and_only_it(tmp_path):
    found = {c.id: c for c in tool.collect(_with_patient_level(_queries(tmp_path / "q")))}
    assert found["L1"].patient_level and found["L1"].source == "ehr" and found["L1"].kind == "report"
    assert not any(c.patient_level for i, c in found.items() if i != "L1")



def test_collect_marks_pm_patient_level_queries_as_pm_source(tmp_path):
    root = _queries(tmp_path / "q")
    folder = root / "9_pm_patient_level"
    folder.mkdir()
    (folder / "M1_file_examples.sql").write_text("SELECT a.PatientProfileId AS pm_patient_id FROM dbo.PatientProfileAttachment a;\n",
                                                 encoding="utf-8")
    found = {c.id: c for c in tool.collect(root)}
    assert found["M1"].patient_level and found["M1"].source == "pm" and found["M1"].kind == "report"
    assert not any(c.patient_level for i, c in found.items() if i != "M1")

def test_build_writes_patient_level_only_for_those_queries(tmp_path):
    out = tool.build(_with_patient_level(_queries(tmp_path / "q")), tmp_path / "packs", "20261217.3", KEY)
    raw = {q["id"]: q for q in json.loads((out / "manifest.json").read_bytes())["queries"]}
    assert raw["L1"]["patient_level"] is True and all("patient_level" not in q for i, q in raw.items() if i != "L1")
    assert raw["L1"]["max_rows"] == qp.MAX_ROWS_LIMIT     # no 5,000 cap since 12/18: the CRN file is ~98k rows


def _patient_level_result():
    return _result_for_sent(key="migration/Oregon/sync/extracts/p/L1/x.csv.gz")


def test_run_report_saves_a_patient_level_file_in_the_phi_folder(tmp_path):
    sqs, s3 = FakeSqs([[_patient_level_result()]]), FakeS3()
    s3.objects["migration/Oregon/sync/extracts/p/L1/x.csv.gz"] = gzip.compress(b"ehr_mrn\nT-1\n")
    path = tool.run_report(sqs, s3, BUCKET, "c", "r", "20261217.3", "L1", tmp_path / "counts", wait_s=60,
                           clock=iter(range(0, 1000, 20)).__next__, stamp="20261217_100000", phi_dir=tmp_path / "phi")
    assert path == tmp_path / "phi" / "L1_20261217_100000.csv" and not (tmp_path / "counts").exists()


@pytest.mark.parametrize("phi_dir", [None, "inside"])
def test_run_report_refuses_a_patient_level_file_without_a_safe_folder(tmp_path, phi_dir):
    sqs, s3 = FakeSqs([[_patient_level_result()]]), FakeS3()
    s3.objects["migration/Oregon/sync/extracts/p/L1/x.csv.gz"] = gzip.compress(b"ehr_mrn\nT-1\n")
    target = tool.APP.parents[2] / "query_results" if phi_dir == "inside" else None
    with pytest.raises(tool.ToolError, match="patient data"):
        tool.run_report(sqs, s3, BUCKET, "c", "r", "20261217.3", "L1", tmp_path / "counts", wait_s=60,
                        clock=iter(range(0, 1000, 20)).__next__, phi_dir=target)
    assert not (tmp_path / "counts").exists()
