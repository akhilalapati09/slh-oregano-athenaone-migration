"""Unit tests for ehr_bridge/run_audit.py (fake database, synthetic data).   python -m pytest ehr_bridge/tests -q"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import run_audit as ra  # noqa: E402
from test_clinical_extract import FakeDb  # noqa: E402


def test_audit_selection_by_code_and_all():
    assert [f.name for f in ra.audit_files(["a6"])] == ["EHR_A6_history_sources.sql"]
    assert len(ra.audit_files(["all"])) == len(list(ra.AUDIT_DIR.glob("EHR_A*.sql"))) >= 7
    with pytest.raises(SystemExit):
        ra.audit_files(["A99"])


def test_every_audit_query_is_patient_free_input():
    for f in ra.audit_files(["all"]):
        for s in ra.st.statements(f.read_text(encoding="utf-8")):
            assert not ra.st.binds(s), f.name


def test_runs_each_query_to_its_own_csv(tmp_path, monkeypatch):
    monkeypatch.setattr(ra.getpass, "getpass", lambda *a: "pw-secret")
    db = FakeDb()
    assert ra.main(["A6", "--out", str(tmp_path)], connect=db.connect) == 0
    outs = sorted(p.name.rsplit("_", 2)[0] for p in tmp_path.glob("*.csv"))
    assert outs == [f"EHR_A6_history_sources_{q}" for q in "ABCDE"]
    with open(next(tmp_path.glob("EHR_A6_history_sources_A_*.csv")), newline="", encoding="utf-8") as fh:
        assert list(csv.reader(fh))[0] == ["NAME", "HDID"]       # header from the cursor (fake lookup shape)
    assert db.commits == db.calls == 5                           # every query in its own read-only transaction


def test_a_failing_query_is_reported_and_the_rest_still_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ra.getpass, "getpass", lambda *a: "pw-secret")
    db = FakeDb(fail_on=2, fail_msg="ORA-00942: table or view does not exist")
    assert ra.main(["A6", "--out", str(tmp_path)], connect=db.connect) == 1
    out = capsys.readouterr().out
    assert "[ERROR] EHR_A6_history_sources_B: ORA-00942" in out and "4 OK, 1 ERROR" in out
    assert "pw-secret" not in out


def test_storage_location_query_never_returns_more_than_the_server_or_share():
    """2026-11-25: 'http://server\folder\file' came back whole, with a patient name and date of birth in the file name."""
    sql = (ra.AUDIT_DIR / "EHR_A8_document_file_types.sql").read_text(encoding="utf-8")
    assert "[^/]+')" not in sql                                        # the pattern that ran to the end of the path
    assert "[A-Za-z0-9.:_-]+" in sql and "REPLACE(TRIM(x.MONIKER), '/', CHR(92))" in sql
