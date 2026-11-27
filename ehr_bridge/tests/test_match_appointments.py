"""Unit tests for ehr_bridge/match_appointments.py (synthetic rows, fake databases)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import match_appointments as ma  # noqa: E402


def pm(pid, when, appt_id, state="SCHEDULED", provider="Doc A"):
    return ma.PmAppt(pid, when, appt_id, state, provider)


def ehr(pid, when, status=0, ext="", book="BOOK A", home="ONA", since=False):
    return ma.EhrAppt(pid, when, status, ext, book, home, since)


T1, T2, T3 = "2026-12-01 09:00", "2026-12-01 10:30", "2026-12-02 09:00"


def test_exact_match_and_external_id_comparison():
    r = ma.compare([pm("1", T1, "77"), pm("2", T1, "78")], [ehr("1", T1, ext="77"), ehr("2", T1, ext="MIK-78")])
    assert r.pm_side == {"in EHR: same patient, date and time": 2}
    assert r.ehr_side == {"in PM: same patient, date and time": 2}
    assert r.ext_id == {"equal to the PM appointment ID": 1, "ends with the PM appointment ID": 1}
    assert r.provider_book == {("Doc A", "BOOK A"): 2}


def test_external_id_needs_a_boundary_before_the_pm_id():
    r = ma.compare([pm("1", T1, "77")], [ehr("1", T1, ext="1177")])
    assert r.ext_id == {"different": 1}


def test_pm_side_outcomes():
    r = ma.compare([pm("1", T1, "1"), pm("2", T1, "2"), pm("3", T1, "3"), pm("4", T1, "4", state="CANCELED")],
                   [ehr("1", T2), ehr("2", T1, status=2)])
    assert r.pm_side == {"in EHR: same patient and date, other time": 1, "in EHR: but canceled there": 1, "NOT in the EHR": 1}


def test_ehr_side_outcomes_split_by_books_seen_in_matches():
    r = ma.compare([pm("1", T1, "1"), pm("2", T1, "2", state="CANCELED"), pm("4", T2, "4")],
                   [ehr("1", T1), ehr("2", T1), ehr("3", T1, since=True), ehr("3", T3, book="UROLOGY", home="OUI"), ehr("4", T1)])
    assert r.ehr_side == {"in PM: same patient, date and time": 1, "in PM: but canceled there": 1,
                          "in PM: same patient and date, other time": 1, "NOT in PM": 2}
    assert r.ehr_only_ours == {("BOOK A", "ONA"): [1, 1]}                 # [appointments, created since the cut-off]
    assert r.ehr_only_other == {("UROLOGY", "OUI"): [1, 0]}


def test_one_chance_match_does_not_make_a_book_ours():
    rows = [ehr("9", T1, book="UROLOGY")] + [ehr(str(i), T3, book="UROLOGY") for i in range(100, 130)]
    r = ma.compare([pm("9", T1, "1")], rows)
    assert not r.ehr_only_ours and r.ehr_only_other == {("UROLOGY", "ONA"): [30, 0]}


def test_duplicate_rows_are_matched_one_to_one():
    r = ma.compare([pm("1", T1, "1"), pm("1", T1, "2")], [ehr("1", T1)])
    assert r.pm_side == {"in EHR: same patient, date and time": 1, "NOT in the EHR": 1}


def test_patient_ids_are_compared_without_spaces_or_case():
    assert ma.norm_id(" 12a ") == ma.norm_id("12A") == "12A"


def test_ehr_time_is_seconds_after_midnight():
    assert ma.ehr_when("2026-12-01", 32400) == T1 and ma.ehr_when("2026-12-01", None) == "2026-12-01 00:00"


class FakeEhr:
    def __init__(self, rows):
        self.rows, self.closed = rows, False

    def fetch(self, sql, ids, binds=None):
        return [], self.rows

    def close(self):
        self.closed = True


class FakePm:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.sql.append(sql)

    def fetchall(self):
        return self.rows

    def close(self):
        pass


def test_report_holds_no_patient_values(tmp_path):
    e = FakeEhr([("SECRETPID", "2026-12-01", 32400, 0, "SECRETEXT77", "BOOK A", "ONA", 1)])
    p = FakePm([("SECRETPID", "2026-12-01 09:00", 77, "SCHEDULED", "Doc A")])
    assert ma.main(["--out", str(tmp_path), "--pm-server", "h", "--pm-database", "d"], ehr=e, pm=p) == 0
    text = next(tmp_path.glob("appointment_match_*.txt")).read_text(encoding="utf-8")
    assert "SECRET" not in text and "2026-12-01 09:00" not in text and "in EHR: same patient, date and time" in text
    assert e.closed


def test_queries_are_read_only():
    for sql in (ma.EHR_SQL, ma.PM_SQL):
        s = " ".join(sql.upper().split())
        assert s.startswith(("SELECT", "WITH"))
        assert not any(w in s for w in ("INSERT ", "UPDATE ", "DELETE ", "MERGE ", "EXEC ", " INTO "))
    assert ":" not in ma.EHR_SQL.replace("HH24:MI", "") and "FETCH FIRST" not in ma.EHR_SQL.upper()


def test_pm_connection_comes_from_the_agent_config(tmp_path):
    c = tmp_path / "agent_config.json"
    c.write_text(json.dumps({"pm_server": "S", "pm_database": "D", "pm_port": 1444, "pm_windows_auth": True}), encoding="utf-8")
    assert ma.pm_settings(str(c), None, None, 1433) == ("S", "D", 1444)
    assert ma.pm_settings(None, "X", "Y", 1433) == ("X", "Y", 1433)
    with pytest.raises(SystemExit):
        ma.pm_settings(None, None, None, 1433)


def test_a_failed_query_reports_the_error_class_only(tmp_path, capsys):
    class Bad(FakePm):
        def execute(self, sql, params=None):
            if "Appointments" in sql:
                raise RuntimeError("value 'SECRETPID' is bad")
    assert ma.main(["--out", str(tmp_path), "--pm-server", "h", "--pm-database", "d"], ehr=FakeEhr([]), pm=Bad([])) == 2
    assert "SECRET" not in capsys.readouterr().out and not list(tmp_path.glob("*.txt"))
