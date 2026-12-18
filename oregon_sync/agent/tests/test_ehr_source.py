"""Unit tests for oregon_sync/agent/sources/ehr.py, the extract_for_ids function it reuses from ehr_bridge/clinical_extract.py
and oregon_sync/agent/sql/ehr/changed_patients.sql. Synthetic data only; the database is a fake connection, nothing touches
a real server.
   py -m pytest oregon_sync/agent/tests/test_ehr_source.py -q"""
from __future__ import annotations

import csv
import gzip
import logging
import re
from pathlib import Path

import pytest

from ehr_bridge.tests.test_clinical_extract import FakeDb
from ehr_bridge.tests.test_segment_test import syntax_newer_than_11g, with_names_equal_to_tables
from oregon_sync.agent.sources import ehr
from oregon_sync.agent.sources.ehr import EhrSource, EhrSourceError

ce = ehr.clinical_extract
st = ce.st
SECRET = "TESTPATIENT"
IDS = ["TP-1001", "TP-1002", "TP-1003"]
SINCE = r"TO_DATE\(:since, 'YYYY-MM-DD\"T\"HH24:MI:SS'\)"
CHANGE_TABLES = ("PERSON", "APPT", "DOCUMENT", "PROBLEM", "MEDICATE", "ALLERGY", "OBS", "ORDERS", "IMMUNIZATION",
                 "FAMILYHEALTHHISTORY")


class RecordingCursor:
    def __init__(self, con):
        self.con, self.arraysize, self.description, self._rows = con, 0, None, []

    def execute(self, sql, params=None):
        self.con.log.append((sql, params))
        if sql.startswith("SET TRANSACTION"):
            return
        names, self._rows = self.con.respond(sql, params)
        self.description = [(n,) for n in names]

    def fetchall(self):
        return self._rows


class RecordingCon:
    """Records every statement (and COMMIT) in order; answers through `respond(sql, params) -> (names, rows)`."""

    def __init__(self, respond):
        self.respond, self.log, self.call_timeout = respond, [], 0

    def cursor(self): return RecordingCursor(self)
    def gettype(self, name): return None
    def commit(self): self.log.append(("COMMIT", None))
    def close(self): pass


def recording_db(respond):
    con = RecordingCon(respond)
    return ce.Db("pw-secret", connect=lambda *a: con), con


def changed_sql() -> str:
    return st.statements(ehr.CHANGED_PATIENTS_FILE.read_text(encoding="utf-8"))[0]


def gz_rows(path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        return list(csv.reader(fh))


# ---------- the reusable runner function ----------

def test_extract_for_ids_matches_cli_output(tmp_path, monkeypatch):
    ids_file = tmp_path / "ids.txt"
    ids_file.write_text("PatientId\n" + "\n".join(IDS) + "\n", encoding="utf-8")
    monkeypatch.setattr(ce.getpass, "getpass", lambda *a: "pw-secret")
    assert ce.main(["--ids-file", str(ids_file), "--out", str(tmp_path / "cli"), "--segments", "S01,S05"],
                   connect=FakeDb().connect) == 0
    cli_dir = next((tmp_path / "cli").glob("run_*"))
    fn_dir = tmp_path / "fn"
    fn_dir.mkdir()
    rows = ce.extract_for_ids(ce.Db("pw-secret", FakeDb().connect), IDS, fn_dir, ["S01", "S05"])
    assert rows == {"EHR_S01_problems": 6, "EHR_S05_vitals_A": 6, "EHR_S05_vitals_B": 1}
    cli_files = {p.name: p.read_bytes() for p in cli_dir.iterdir() if p.name != "extract_log.txt"}
    assert {p.name: p.read_bytes() for p in fn_dir.iterdir()} == cli_files
    assert set(cli_files) == {"EHR_S01_problems.csv", "EHR_S05_vitals_A.csv", "EHR_S05_vitals_B.csv", "manifest.json"}


def test_every_runner_segment_has_a_by_person_query():
    for seg in ehr.RUNNER_SEGMENTS:
        files = ce.segment_files(ce.SEGMENT_DIR, [seg])
        assert len(files) == 1, seg
        assert ce.query_jobs(files)[0]["per_patient"], seg
    assert ce.segment_files(ce.SEGMENT_DIR, ["S10"]) == []          # per document (:sdid): not run by the runner


# ---------- extract ----------

def test_extract_writes_only_gzip_csv_and_returns_rows_per_query(tmp_path, caplog):
    out = tmp_path / "batch1"
    with caplog.at_level(logging.INFO):
        rows = EhrSource(ce.Db("pw-secret", FakeDb().connect)).extract(IDS, out, segments=("S01", "S05"))
    assert rows == {"EHR_S01_problems": 6, "EHR_S05_vitals_A": 6, "EHR_S05_vitals_B": 1}
    assert sorted(p.name for p in out.iterdir()) == ["EHR_S01_problems.csv.gz", "EHR_S05_vitals_A.csv.gz",
                                                     "EHR_S05_vitals_B.csv.gz"]
    problems = gz_rows(out / "EHR_S01_problems.csv.gz")
    assert problems[0] == ["Client Record Number 1", "Last Name", "src_row"]
    assert len(problems) == 1 + 6 and {r[0] for r in problems[1:]} == set(IDS)
    for phi in (*IDS, "TESTNAME", "pw-secret"):
        assert phi not in caplog.text


def test_extract_sends_each_id_once_in_sorted_order(tmp_path):
    db = FakeDb()
    EhrSource(ce.Db("pw", db.connect)).extract(["TP-1003", "TP-1001", "TP-1003"], tmp_path / "o", segments=("S01",))
    assert [r[0] for r in gz_rows(tmp_path / "o" / "EHR_S01_problems.csv.gz")[1:]] == ["TP-1001"] * 2 + ["TP-1003"] * 2


def test_extract_refuses_a_non_empty_out_dir(tmp_path):
    (tmp_path / "old.csv.gz").write_bytes(b"x")
    db = FakeDb()
    with pytest.raises(EhrSourceError) as err:
        EhrSource(ce.Db("pw", db.connect)).extract(IDS, tmp_path, segments=("S01",))
    assert err.value.code == "OUT_DIR_NOT_EMPTY" and db.calls == 0


@pytest.mark.parametrize("bad", ["1' OR 1=1", "", "9" * 21, SECRET + " X"])
def test_extract_rejects_an_invalid_pm_id_without_echoing_it(tmp_path, bad):
    db = FakeDb()
    with pytest.raises(EhrSourceError) as err:
        EhrSource(ce.Db("pw", db.connect)).extract(["TP-1001", bad], tmp_path / "o", segments=("S01",))
    assert err.value.code == "INVALID_PM_ID" and db.calls == 0 and not (tmp_path / "o").exists()
    if bad:
        assert bad not in str(err.value)


def test_extract_needs_at_least_one_id(tmp_path):
    with pytest.raises(EhrSourceError) as err:
        EhrSource(ce.Db("pw", FakeDb().connect)).extract([], tmp_path / "o", segments=("S01",))
    assert err.value.code == "NO_PATIENT_IDS"


def test_extract_by_default_runs_s00_to_s09(tmp_path):
    out = tmp_path / "o"
    rows = EhrSource(ce.Db("pw", FakeDb().connect)).extract(IDS, out)
    keys = [j["key"] for j in ce.query_jobs(ce.segment_files(ce.SEGMENT_DIR, list(ehr.RUNNER_SEGMENTS)))]
    assert list(rows) == keys and {k[:7] for k in keys} == {f"EHR_{s}" for s in ehr.RUNNER_SEGMENTS}
    assert sorted(p.name for p in out.iterdir()) == sorted(f"{k}.csv.gz" for k in keys)


@pytest.mark.parametrize("segments", [ehr.RUNNER_SEGMENTS + ("S10",), ["S10"], ("S99",), ("s01",), ()])
def test_extract_refuses_a_segment_the_runner_does_not_run(tmp_path, segments):
    db = FakeDb()
    with pytest.raises(EhrSourceError) as err:
        EhrSource(ce.Db("pw", db.connect)).extract(IDS, tmp_path / "o", segments=segments)
    assert err.value.code == ("NO_SEGMENTS" if not segments else "UNSUPPORTED_SEGMENT")
    assert db.calls == 0 and not (tmp_path / "o").exists()


@pytest.mark.parametrize("path", [r"\\tsclient\C\Users\x\Exports\o", "//server/share/o", r"\\fileserver\phi\o"])
def test_extract_refuses_a_network_out_dir(path):
    db = FakeDb()
    with pytest.raises(EhrSourceError) as err:
        EhrSource(ce.Db("pw", db.connect)).extract(IDS, Path(path), segments=("S01",))
    assert err.value.code == "OUT_DIR_NOT_LOCAL" and db.calls == 0 and "tsclient" not in str(err.value)


def test_extract_reports_a_missing_query_file(tmp_path, monkeypatch):
    monkeypatch.setattr(ce, "SEGMENT_DIR", tmp_path / "no_pack")
    with pytest.raises(EhrSourceError) as err:
        EhrSource(ce.Db("pw", FakeDb().connect)).extract(IDS, tmp_path / "o", segments=("S01",))
    assert err.value.code == "SEGMENT_QUERY_MISSING" and err.value.segment == "S01"


def test_a_failed_query_raises_a_typed_error_and_leaves_no_plain_csv_or_bookkeeping(tmp_path):
    db = FakeDb(fail_on=2, fail_msg=f"ORA-00942: table or view does not exist {SECRET}")
    out = tmp_path / "o"
    with pytest.raises(EhrSourceError) as err:
        EhrSource(ce.Db("pw", db.connect)).extract(IDS, out, segments=("S01", "S05"))
    assert err.value.code == "EHR_EXTRACT_FAILED" and err.value.segment == "EHR_S05_vitals_A"
    assert err.value.error == "QueriesFailed" and SECRET not in str(err.value)
    assert db.calls == 3                                             # the other queries still ran
    assert list(out.iterdir()) == []


def test_a_write_failure_while_compressing_leaves_no_partial_file(tmp_path, monkeypatch):
    def broken(src, dst, length=0):
        dst.write(b"partial")
        raise OSError("disk full")
    monkeypatch.setattr(ehr.shutil, "copyfileobj", broken)
    out = tmp_path / "o"
    with pytest.raises(EhrSourceError) as err:
        EhrSource(ce.Db("pw", FakeDb().connect)).extract(IDS, out, segments=("S01",))
    assert err.value.code == "EHR_EXTRACT_FAILED" and err.value.error == "OSError"
    assert list(out.iterdir()) == []


# ---------- server time ----------

def test_server_time_format():
    db, con = recording_db(lambda sql, p: (["T"], [("2026-11-23T14:05:09",)]))
    value = EhrSource(db).server_time()
    assert ehr.SERVER_TIME_SQL == """SELECT TO_CHAR(SYSTIMESTAMP, 'YYYY-MM-DD"T"HH24:MI:SS') FROM DUAL"""
    assert value == "2026-11-23T14:05:09" and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", value)
    assert con.log == [(ehr.SERVER_TIME_SQL, {}), ("COMMIT", None), ("SET TRANSACTION READ ONLY", None)]
    assert con.call_timeout == ce.CALL_TIMEOUT_MS


def test_server_time_refuses_an_unexpected_value():
    db, _ = recording_db(lambda sql, p: (["T"], [("23-NOV-26",)]))
    with pytest.raises(EhrSourceError) as err:
        EhrSource(db).server_time()
    assert err.value.code == "EHR_SERVER_TIME_INVALID"


# ---------- changed patients ----------

def test_changed_patients_single_bind_and_11g_syntax():
    stmts = st.statements(ehr.CHANGED_PATIENTS_FILE.read_text(encoding="utf-8"))
    assert len(stmts) == 1
    stmt = stmts[0]
    assert st.binds(stmt) == {"since"}
    assert syntax_newer_than_11g(stmt) is None
    assert not with_names_equal_to_tables(stmt)
    assert stmt.upper().startswith(("SELECT", "WITH"))
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|TRUNCATE|GRANT|EXECUTE|BEGIN|DECLARE|CALL)\b",
                         stmt, re.I)


@pytest.mark.parametrize("table", CHANGE_TABLES)
def test_changed_patients_reads_both_dates_of_every_table_on_the_bare_column(table):
    assert re.search(rf"SELECT PID FROM ML\.{table}\s+WHERE DB_CREATE_DATE >= {SINCE}\s+OR DB_UPDATED_DATE >= {SINCE}",
                     changed_sql()), table


def test_changed_patients_links_pm_ids_like_segment_00():
    stmt = changed_sql()
    assert re.match(r"SELECT DISTINCT TRIM\(e\.EXTERNALID\) AS pm_patient_id\b", stmt)
    assert "JOIN ML.EXTID e  ON e.INTERNALID = chg.PID AND e.EXTERNALSPACE = 1488220451000640" in stmt
    assert "JOIN ML.PERSON p ON p.PID = e.INTERNALID" in stmt


def test_changed_patients_joins_one_row_per_changed_chart():
    """UNION (not UNION ALL) de-duplicates the changed PIDs before the EXTID / PERSON joins."""
    stmt = changed_sql()
    assert not re.search(r"\bUNION\s+ALL\b", stmt, re.I)
    assert len(re.findall(r"\bUNION\b", stmt)) == len(CHANGE_TABLES) - 1
    assert re.search(r"\)\s+chg\s+JOIN ML\.EXTID e ", stmt)


def test_changed_patients_binds_since_and_returns_sorted_distinct_ids():
    db, con = recording_db(lambda sql, p: (["PM_PATIENT_ID"], [("TP-1003",), ("TP-1001",), (None,), ("TP-1003",)]))
    assert EhrSource(db).changed_patients("2026-11-23T14:05:09") == ["TP-1001", "TP-1003"]
    assert con.log == [(changed_sql(), {"since": "2026-11-23T14:05:09"}), ("COMMIT", None),
                       ("SET TRANSACTION READ ONLY", None)]


def test_changed_patients_drops_invalid_ids_and_logs_the_count_only(caplog):
    bad = ["TP 1001", f"{SECRET}'X"]
    db, _ = recording_db(lambda sql, p: (["PM_PATIENT_ID"], [("TP-1002",), (bad[0],), ("TP-1001",), (bad[1],)]))
    with caplog.at_level(logging.INFO):
        assert EhrSource(db).changed_patients("2026-11-23T14:05:09") == ["TP-1001", "TP-1002"]
    assert any("2 invalid" in r.getMessage() for r in caplog.records)
    for value in bad:
        assert not any(value in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("since", ["2026-11-23 14:05:09", "2026-13-01T00:00:00", "2026-11-23T14:05", "x' OR 1=1", None])
def test_changed_patients_rejects_a_bad_since_before_any_query(since):
    db, con = recording_db(lambda sql, p: pytest.fail("no query expected"))
    with pytest.raises(EhrSourceError) as err:
        EhrSource(db).changed_patients(since)
    assert err.value.code == "INVALID_SINCE" and con.log == []
    if since:
        assert since not in str(err.value)


def test_changed_patients_database_error_is_typed_without_the_driver_message():
    def fail(sql, p):
        raise RuntimeError(f"ORA-00942: table or view does not exist {SECRET}")
    db, _ = recording_db(fail)
    with pytest.raises(EhrSourceError) as err:
        EhrSource(db).changed_patients("2026-11-23T14:05:09")
    assert err.value.code == "EHR_CHANGED_PATIENTS_FAILED" and err.value.error == "ExtractError"
    assert SECRET not in str(err.value)


def test_gzip_output_is_deterministic(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for out in (a, b):
        EhrSource(ce.Db("pw", FakeDb().connect)).extract(IDS, out, segments=("S01",))
    data = (a / "EHR_S01_problems.csv.gz").read_bytes()
    assert data == (b / "EHR_S01_problems.csv.gz").read_bytes() and data[:2] == b"\x1f\x8b"


# ---------- report (run_report: one signed pack query, streamed to gzip CSV)
class StreamCursor(RecordingCursor):
    def execute(self, sql, params=None):
        super().execute(sql, params)
        self._left = list(self._rows)

    def fetchmany(self, n):
        out, self._left = self._left[:n], self._left[n:]
        return out


class StreamCon(RecordingCon):
    def cursor(self): return StreamCursor(self)


def stream_db(respond):
    con = StreamCon(respond)
    return ce.Db("pw-secret", connect=lambda *a: con), con


def test_report_streams_rows_to_gzip_csv(tmp_path):
    db, con = stream_db(lambda sql, p: (["ALLERGY_NAME", "PATIENTS"], [("Sulfa", 12), ("Penicillin", None)]))
    out = tmp_path / "report.csv.gz"
    assert EhrSource(db).report("SELECT 1 FROM DUAL", out, 10) == 2
    assert gz_rows(out) == [["allergy_name", "PATIENTS"], ["Sulfa", "12"], ["Penicillin", ""]]
    assert ("COMMIT", None) in con.log                  # the read-only transaction is ended


def test_report_identifying_column_stops_before_any_row(tmp_path):
    db, _ = stream_db(lambda sql, p: (["PID", "PATIENTS"], [(SECRET, 1)]))
    out = tmp_path / "report.csv.gz"
    with pytest.raises(EhrSourceError) as err:
        EhrSource(db).report("SELECT 1 FROM DUAL", out, 10)
    assert err.value.code == "REPORT_IDENTIFIES_PATIENTS" and not out.exists() and SECRET not in str(err.value)


def test_report_over_max_rows_stops_and_removes_the_file(tmp_path):
    db, _ = stream_db(lambda sql, p: (["N"], [(i,) for i in range(11)]))
    out = tmp_path / "report.csv.gz"
    with pytest.raises(EhrSourceError) as err:
        EhrSource(db).report("SELECT 1 FROM DUAL", out, 10)
    assert err.value.code == "REPORT_TOO_MANY_ROWS" and not out.exists()


def test_report_database_error_is_coded_and_transient_kept_as_cause(tmp_path):
    def respond(sql, p):
        raise RuntimeError("ORA-03113: end-of-file on communication channel " + SECRET)
    db, _ = stream_db(respond)
    with pytest.raises(EhrSourceError) as err:
        EhrSource(db).report("SELECT 1 FROM DUAL", tmp_path / "r.csv.gz", 10)
    assert err.value.code == "EHR_REPORT_FAILED" and isinstance(err.value.__cause__, ce.Transient)
    assert SECRET not in str(err.value)


def test_report_refuses_a_network_path():
    db, _ = stream_db(lambda sql, p: (["N"], []))
    with pytest.raises(EhrSourceError) as err:
        EhrSource(db).report("SELECT 1 FROM DUAL", Path("//server/share/r.csv.gz"), 10)
    assert err.value.code == "OUT_DIR_NOT_LOCAL"


# ---------- attached files (S11) and the client user list ----------


def test_document_segment_s11_is_accepted_and_binds_the_user_list(tmp_path):
    from ehr_bridge.tests.test_s11_attached_files import ListCon
    seen: list = []
    source = EhrSource(ce.Db("pw", connect=lambda *a: ListCon(seen)), user_pvids=("1000000000000001",))
    rows = source.extract(IDS, tmp_path / "o", segments=ehr.DOCUMENT_SEGMENTS)
    assert list(rows) == ["EHR_S11_attached_files"] and source.user_pvids == ("1000000000000001",)
    assert seen[0][1]["ona_pvids"] == ["1000000000000001"] and "TABLE(:ona_pvids)" in seen[0][0]


def test_without_a_user_list_the_runner_keeps_the_placeholder(tmp_path):
    from ehr_bridge.tests.test_s11_attached_files import ListCon
    seen: list = []
    EhrSource(ce.Db("pw", connect=lambda *a: ListCon(seen))).extract(IDS, tmp_path / "o", segments=("S09",))
    assert "ona_pvids" not in seen[0][1] and ce.ONA_PLACEHOLDER in seen[0][0]


def test_user_list_loads_from_the_first_existing_file(tmp_path):
    bundled, repo = tmp_path / "ref.csv", tmp_path / "repo.csv"
    repo.write_text("PVID\n1000000000000002\n", encoding="utf-8")
    assert ehr.load_user_pvids([bundled, repo]) == ("1000000000000002",)
    assert ehr.load_user_pvids([bundled]) == ()
    bundled.write_text("PVID,staff_name\n1,X\n", encoding="utf-8")
    with pytest.raises(EhrSourceError) as err:
        ehr.load_user_pvids([bundled, repo])
    assert err.value.code == "USER_LIST_INVALID"


def test_the_repo_user_list_is_found():
    assert len(ehr.load_user_pvids()) == 400


def test_a_patient_level_report_may_carry_identifying_columns(tmp_path):
    db, _ = stream_db(lambda sql, p: (["EHR_MRN", "DOCUMENT_ID"], [("TEST-1", 11)]))
    out = tmp_path / "report.csv.gz"
    assert EhrSource(db).report("SELECT 1 FROM DUAL", out, 10, patient_level=True) == 1
    assert gz_rows(out)[1] == ["TEST-1", "11"]


def test_a_patient_level_report_still_stops_over_max_rows(tmp_path):
    db, _ = stream_db(lambda sql, p: (["EHR_MRN"], [(str(i),) for i in range(11)]))
    out = tmp_path / "report.csv.gz"
    with pytest.raises(EhrSourceError) as err:
        EhrSource(db).report("SELECT 1 FROM DUAL", out, 10, patient_level=True)
    assert err.value.code == "REPORT_TOO_MANY_ROWS" and not out.exists()
