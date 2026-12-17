"""Unit tests for ehr_bridge/clinical_extract.py. Synthetic data only, fake database.
   python -m pytest ehr_bridge/tests -q"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import clinical_extract as ce  # noqa: E402


def test_batched_swaps_the_single_patient_filter_for_a_collection():
    stmt = "WITH link AS (SELECT 1 FROM ML.EXTID e WHERE TRIM(e.EXTERNALID) = :pm_patient_id) SELECT * FROM link"
    out = ce.batched(stmt)
    assert "TABLE(:pm_ids)" in out and ":pm_patient_id" not in out


def test_batched_refuses_a_statement_it_cannot_rewrite_safely():
    with pytest.raises(ce.ExtractError):
        ce.batched("SELECT 1 FROM t WHERE a = :pm_patient_id")


def test_every_segment_file_rewrites_to_batch_form():
    jobs = ce.query_jobs(sorted(ce.SEGMENT_DIR.glob("EHR_S0*.sql")))
    keys = [j["key"] for j in jobs]
    assert "EHR_S05_vitals_A" in keys and "EHR_S05_vitals_B" in keys and "EHR_S09_documents_index" in keys
    for j in jobs:
        assert (":pm_ids" in j["sql"]) == j["per_patient"], j["key"]
        assert ":pm_patient_id" not in j["sql"], j["key"]
    assert [j["key"] for j in jobs if not j["per_patient"]] == ["EHR_S05_vitals_B", "EHR_S06_social_history_B"]


def test_read_ids_dedupes_skips_headers_and_counts_invalid_without_echo():
    ids, bad = ce.read_ids(["PatientId", "1001", " 1002 ", "1001", "", "# note", "1' OR 1=1", '"1003"'])
    assert ids == ["1001", "1002", "1003"] and bad == 1


@pytest.mark.parametrize("path", [r"\\tsclient\C\Users\x\Exports", "//server/share", r"\\fileserver\phi"])
def test_output_must_be_a_local_folder(path):
    with pytest.raises(SystemExit):
        ce.local_out_dir(path)


def test_column_names_keep_athena_headers_and_lower_case_unquoted_aliases():
    assert [ce.column_name(c) for c in ("Last Name", "DOB", "SRC_EHR_MRN", "INCLUDE_FLAG")] == \
        ["Last Name", "DOB", "src_ehr_mrn", "include_flag"]


# ---------- fake database ----------

class FakeList:
    def __init__(self, items): self.items = list(items)


class FakeType:
    def newobject(self, items): return FakeList(items)


class FakeCursor:
    def __init__(self, db): self.db, self.arraysize, self.description, self._rows = db, 0, None, []

    def execute(self, sql, params=None):
        if sql.startswith("SET TRANSACTION"):
            return
        self.db.calls += 1
        if self.db.fail_on == self.db.calls:
            raise RuntimeError(self.db.fail_msg)
        if "IS NOT NULL)" in sql and ":pm_ids" not in sql:                 # version 2: every patient
            self.description = [("Client Record Number 1",), ("Last Name",)]
            self._rows = [(str(5000 + n), "TESTNAME") for n in range(12001)]
        elif "pm_ids" in (params or {}):
            ids = params["pm_ids"].items
            self.description = [("Client Record Number 1",), ("Last Name",), ("SRC_ROW",)]
            self._rows = [(i, "TESTNAME", n) for i in ids for n in (1, 2)]   # 2 synthetic rows per patient
        else:
            self.description, self._rows = [("NAME",), ("HDID",)], [("LOOKUP", 7)]

    def fetchall(self): return self._rows

    def fetchmany(self, n):
        out, self._rows = self._rows[:n], self._rows[n:]
        return out


class FakeCon:
    def __init__(self, db): self.db, self.call_timeout = db, 0
    def cursor(self): return FakeCursor(self.db)
    def gettype(self, name): assert name == "SYS.ODCIVARCHAR2LIST"; return FakeType()
    def commit(self): self.db.commits += 1
    def close(self): self.db.closed += 1


class FakeDb:
    def __init__(self, fail_on=0, fail_msg=""):
        self.calls = self.commits = self.closed = self.connects = 0
        self.fail_on, self.fail_msg = fail_on, fail_msg

    def connect(self, *a):
        self.connects += 1
        return FakeCon(self)


def run(tmp_path, monkeypatch, db, *extra):
    ids = tmp_path / "ids.txt"
    ids.write_text("PatientId\n1001\n1002\n1003\n", encoding="utf-8")
    monkeypatch.setattr(ce.getpass, "getpass", lambda *a: "pw-secret")
    return ce.main(["--ids-file", str(ids), "--out", str(tmp_path / "out"), "--segments", "S01,S05", "--batch", "2",
                    *extra], connect=db.connect)


def read(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def test_end_to_end_writes_one_csv_per_query_with_every_patient(tmp_path, monkeypatch):
    db = FakeDb()
    assert run(tmp_path, monkeypatch, db) == 0
    run_dir = next((tmp_path / "out").glob("run_*"))
    prob = read(run_dir / "EHR_S01_problems.csv")
    assert prob[0] == ["Client Record Number 1", "Last Name", "src_row"]
    assert len(prob) == 1 + 3 * 2 and {r[0] for r in prob[1:]} == {"1001", "1002", "1003"}
    assert read(run_dir / "EHR_S05_vitals_B.csv") == [["name", "hdid"], ["LOOKUP", "7"]] or \
        read(run_dir / "EHR_S05_vitals_B.csv")[1] == ["LOOKUP", "7"]
    assert db.commits == db.calls                       # every query ends its read-only transaction
    log = (run_dir / "extract_log.txt").read_text(encoding="utf-8")
    for phi in ("TESTNAME", "1001", "pw-secret"):
        assert phi not in log
    assert "EHR_S01_problems: DONE 6 rows" in log


def test_transient_fault_reconnects_and_completes_without_duplicates(tmp_path, monkeypatch):
    monkeypatch.setattr(ce.time, "sleep", lambda s: None)
    db = FakeDb(fail_on=2, fail_msg="ORA-03113: end-of-file on communication channel")
    assert run(tmp_path, monkeypatch, db) == 0
    run_dir = next((tmp_path / "out").glob("run_*"))
    assert len(read(run_dir / "EHR_S01_problems.csv")) == 1 + 6 and db.connects == 2


def test_hard_error_fails_that_query_only_and_resume_finishes_it_without_duplicates(tmp_path, monkeypatch):
    db = FakeDb(fail_on=2, fail_msg="ORA-00942: table or view does not exist")
    assert run(tmp_path, monkeypatch, db) == 1                      # S01 batch 2 failed, S05 still ran
    run_dir = next((tmp_path / "out").glob("run_*"))
    assert len(read(run_dir / "EHR_S01_problems.csv")) == 1 + 4     # batch 1 kept
    with open(run_dir / "EHR_S01_problems.csv", "a", encoding="utf-8") as fh:
        fh.write("1003,HALF-WRITTEN")                                # simulate a crash mid-batch
    db2 = FakeDb()
    assert run(tmp_path, monkeypatch, db2, "--resume", str(run_dir)) == 0
    rows = read(run_dir / "EHR_S01_problems.csv")
    assert len(rows) == 1 + 6 and not any("HALF-WRITTEN" in c for r in rows for c in r)
    assert "already done" in (run_dir / "extract_log.txt").read_text(encoding="utf-8")


def test_resume_refuses_a_different_patient_list(tmp_path, monkeypatch):
    db = FakeDb()
    run(tmp_path, monkeypatch, db)
    run_dir = next((tmp_path / "out").glob("run_*"))
    other = tmp_path / "other.txt"; other.write_text("9999\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        ce.main(["--ids-file", str(other), "--resume", str(run_dir), "--segments", "S01", "--batch", "2"],
                connect=FakeDb().connect)


def test_placeholder_allowlist_is_reported(tmp_path, monkeypatch):
    db = FakeDb()
    ids = tmp_path / "ids.txt"; ids.write_text("1001\n", encoding="utf-8")
    monkeypatch.setattr(ce.getpass, "getpass", lambda *a: "pw")
    ce.main(["--ids-file", str(ids), "--out", str(tmp_path / "o"), "--segments", "S09"], connect=db.connect)
    log = next((tmp_path / "o").glob("run_*/extract_log.txt")).read_text(encoding="utf-8")
    assert re.search(r"NOTE EHR_S09_documents_index: user allowlist not signed off", log)


# ---------- version 2: all patients (no person condition) ----------

def test_generated_all_patient_files_are_in_sync_and_have_no_person_condition():
    import build_all_patient_queries as gen
    for path, text in gen.outputs().items():
        assert path.exists() and path.read_text(encoding="utf-8") == text, f"{path.name} stale - run the generator"
    jobs = ce.all_jobs(sorted(ce.ALL_DIR.glob("EHR_S0*.sql")))
    assert len(jobs) == len(ce.query_jobs(sorted(ce.SEGMENT_DIR.glob("EHR_S0*.sql"))))
    for j in jobs:
        assert ":pm_patient_id" not in j["sql"] and ":pm_ids" not in j["sql"] and j["stream"], j["key"]


def test_version_2_matches_version_1_except_the_patient_filter():
    for f in sorted(ce.SEGMENT_DIR.glob("EHR_S0*.sql")):
        v1 = __import__("segment_test").statements(f.read_text(encoding="utf-8"))
        v2 = __import__("segment_test").statements((ce.ALL_DIR / f.name).read_text(encoding="utf-8"))
        assert [s.replace(ce.SINGLE, ce.NO_PERSON) for s in v1] == v2, f.name


def run_all(tmp_path, monkeypatch, db, *extra):
    monkeypatch.setattr(ce.getpass, "getpass", lambda *a: "pw-secret")
    return ce.main(["--all", "--out", str(tmp_path / "out"), "--segments", "S01", *extra], connect=db.connect)


def test_all_patients_streams_every_row_to_csv_and_logs_counts_only(tmp_path, monkeypatch):
    db = FakeDb()
    assert run_all(tmp_path, monkeypatch, db) == 0
    run_dir = next((tmp_path / "out").glob("run_*"))
    rows = read(run_dir / "EHR_S01_problems.csv")
    assert rows[0] == ["Client Record Number 1", "Last Name"] and len(rows) == 1 + 12001
    log = (run_dir / "extract_log.txt").read_text(encoding="utf-8")
    assert "version 2 ALL PATIENTS" in log and "EHR_S01_problems: DONE 12001 rows" in log
    for phi in ("TESTNAME", "5000", "pw-secret"):
        assert phi not in log


def test_all_patients_restarts_the_query_cleanly_after_a_connection_fault(tmp_path, monkeypatch):
    monkeypatch.setattr(ce.time, "sleep", lambda s: None)
    db = FakeDb(fail_on=1, fail_msg="ORA-03135: connection lost contact")
    assert run_all(tmp_path, monkeypatch, db) == 0
    run_dir = next((tmp_path / "out").glob("run_*"))
    assert len(read(run_dir / "EHR_S01_problems.csv")) == 1 + 12001 and db.connects == 2


def test_all_patients_resume_skips_finished_queries(tmp_path, monkeypatch):
    db = FakeDb()
    run_all(tmp_path, monkeypatch, db)
    run_dir = next((tmp_path / "out").glob("run_*"))
    db2 = FakeDb()
    assert run_all(tmp_path, monkeypatch, db2, "--resume", str(run_dir)) == 0 and db2.calls == 0


# ---------- time limits (per call timeout, attempts, total budget)
def test_limits_set_the_call_timeout_on_the_connection_and_restore_after():
    fake = FakeDb()
    db = ce.Db("pw", connect=fake.connect)
    with db.limits(call_timeout_ms=300_000, max_attempts=2, total_s=1800):
        db.fetch("SELECT 1 FROM DUAL", None)
        assert db.con.call_timeout == 300_000
    db.fetch("SELECT 1 FROM DUAL", None)
    assert db.con.call_timeout == ce.CALL_TIMEOUT_MS                    # manual runs keep the long default


def test_call_timeout_never_exceeds_the_time_left_in_the_budget(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ce.time, "monotonic", lambda: now[0])
    db = ce.Db("pw", connect=FakeDb().connect)
    with db.limits(call_timeout_ms=300_000, max_attempts=2, total_s=600):
        now[0] += 540                                                  # 60 s left
        db.fetch("SELECT 1 FROM DUAL", None)
        assert db.con.call_timeout == 60_000


def test_an_exhausted_budget_stops_before_the_next_call(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ce.time, "monotonic", lambda: now[0])
    fake = FakeDb()
    db = ce.Db("pw", connect=fake.connect)
    with db.limits(call_timeout_ms=300_000, max_attempts=2, total_s=600):
        now[0] += 601
        with pytest.raises(ce.CommandTimeout):
            db.fetch("SELECT 1 FROM DUAL", None)
    assert fake.calls == 0


def test_a_call_timeout_is_a_command_timeout_and_is_not_retried(monkeypatch):
    monkeypatch.setattr(ce.time, "sleep", lambda s: None)
    fake = FakeDb(fail_on=1, fail_msg="DPY-4024: call timeout of 300000 ms exceeded")
    db = ce.Db("pw", connect=fake.connect)
    with db.limits(call_timeout_ms=300_000, max_attempts=2, total_s=1800), pytest.raises(ce.CommandTimeout):
        db.fetch("SELECT 1 FROM DUAL", None)
    assert fake.calls == 1


def test_attempts_follow_the_limits(monkeypatch):
    monkeypatch.setattr(ce.time, "sleep", lambda s: None)

    class Always(FakeDb):
        def connect(self, *a):
            self.connects += 1
            con = FakeCon(self)
            self.fail_on = self.calls + 1                               # every call fails transiently
            return con
    fake = Always(fail_msg="ORA-03113: end-of-file on communication channel")
    db = ce.Db("pw", connect=fake.connect)
    with db.limits(call_timeout_ms=300_000, max_attempts=2, total_s=1800), pytest.raises(ce.Transient):
        db.fetch("SELECT 1 FROM DUAL", None)
    assert fake.calls == 2


def test_run_jobs_stops_at_a_command_timeout_and_reports_it(tmp_path):
    class Slow:
        def fetch(self, sql, ids):
            raise ce.CommandTimeout("COMMAND_TIMEOUT")
    jobs = [{"key": "EHR_S01_problems", "sql": "x", "per_patient": True, "stream": False},
            {"key": "EHR_S02_medications", "sql": "y", "per_patient": True, "stream": False}]
    prog = ce.Progress(tmp_path, "digest", 500)
    with pytest.raises(ce.QueriesFailed) as info:
        ce.run_jobs(Slow(), jobs, [["1"]], tmp_path, prog, lambda m: None)
    assert info.value.timed_out and info.value.keys == ["EHR_S01_problems"]     # S02 not started


@pytest.mark.parametrize("message,code", [
    ("ORA-00904: \"D\".\"VISDOCID\": invalid identifier", "ORA_00904"),
    ("DPY-4011: the database or network closed the connection", "DPY_4011"),
    ("something odd with a value Smith", "ValueError")])
def test_error_code_keeps_the_database_code_only_never_the_message(message, code):
    assert ce.error_code(ValueError(message)) == code


def test_error_code_looks_through_the_chained_cause():
    try:
        try:
            raise RuntimeError("ORA-01722: invalid number")
        except RuntimeError as inner:
            raise ce.ExtractError("query failed") from inner
    except ce.ExtractError as outer:
        assert ce.error_code(outer) == "ORA_01722"


def test_run_jobs_reports_the_error_code_of_each_failed_query(tmp_path):
    class Broken:
        def fetch(self, sql, ids, *a, **k):
            raise ce.ExtractError("ORA-00904: invalid identifier")
    jobs = [{"key": "EHR_S09_documents_index", "sql": "x", "per_patient": True, "stream": False}]
    with pytest.raises(ce.QueriesFailed) as info:
        ce.run_jobs(Broken(), jobs, [["1"]], tmp_path, ce.Progress(tmp_path, "d", 500), lambda m: None)
    assert info.value.codes == {"EHR_S09_documents_index": "ORA_00904"}
