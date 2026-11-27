"""Unit tests for ehr_bridge/file_access_test.py (synthetic paths, fake database, local temp files)."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import file_access_test as fa  # noqa: E402

S = "\\"
SHARES = (S * 2 + "nscims01" + S + "READDOCS1$", S * 2 + "nscims01" + S + "PC")


def unc(*parts: str) -> str:
    return S * 2 + S.join(parts)


@pytest.mark.parametrize("ref,label", [
    (unc("NSCIMS01.NSC.LOCAL", "ReadDocs1$", "2020", "a.pdf"), SHARES[0]),      # host with the domain, any case
    (unc("nscims01", "PC", "x.pdf"), SHARES[1]),
    (unc("nscims01", "PCX", "x.pdf"), None),                                    # a longer share name is another share
    (unc("evil.example.com", "PC", "x.pdf"), None),                             # never connect to a host not listed
    (unc("nscims01", "PC", "..", "ADMIN$", "x.pdf"), None),                     # never leave the share
    (unc("nscims01", "PC", "a", ".. ", "x.pdf"), None),
    (unc("nscims01", "PC", "x.pdf:stream"), None),
    (unc("nscims01", "PC"), None), ("C:" + S + "x.pdf", None), ("http://nscims01/PC/x.pdf", None), ("", None), (None, None)])
def test_only_files_under_a_listed_share_are_opened(ref, label):
    assert fa.share_of(ref, SHARES) == label


@pytest.mark.parametrize("head,ext,ok", [(b"%PDF-1.4", "pdf", True), (b"<html><b", "pdf", False), (b"II*\x00abcd", "tif", True),
                                         (b"MM\x00*abcd", "tiff", True), (b"\xff\xd8\xff\xe0abcd", "jpg", True),
                                         (b"{\\rtf1ab", "rtf", True), (b"whatever", "xyz", None)])
def test_signature(head, ext, ok):
    assert fa.signature_ok(head, ext) is ok


def test_check_file_outcomes(tmp_path):
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.7 body")
    (tmp_path / "empty.pdf").write_bytes(b"")
    (tmp_path / "bad.pdf").write_bytes(b"<html>login")
    assert fa.check_file(str(tmp_path / "a.pdf"), 5) == ("OK", 13)
    assert fa.check_file(str(tmp_path / "empty.pdf"), 5) == ("EMPTY", 0)
    assert fa.check_file(str(tmp_path / "bad.pdf"), 5) == ("WRONG_TYPE", 11)
    assert fa.check_file(str(tmp_path / "none.pdf"), 5) == ("MISSING", 0)


def test_denied_and_timeout(monkeypatch):
    def denied(_):
        raise PermissionError(13, "denied")
    monkeypatch.setattr(fa, "_probe", denied)
    assert fa.check_file("x.pdf", 5) == ("DENIED", 0)
    release = threading.Event()
    monkeypatch.setattr(fa, "_probe", lambda p: release.wait(30))
    assert fa.check_file("x.pdf", 0.05) == ("TIMEOUT", 0)
    release.set()


def test_other_os_error_reports_the_code_not_the_path(monkeypatch):
    def broken(_):
        raise OSError(5, "I/O error", "secret_patient.pdf")
    monkeypatch.setattr(fa, "_probe", broken)
    assert fa.check_file("secret_patient.pdf", 5) == ("OS_ERROR_5", 0)


def test_a_dead_share_is_abandoned_after_three_timeouts(monkeypatch):
    calls = []
    monkeypatch.setattr(fa, "check_file", lambda p, t: calls.append(p) or ("TIMEOUT", 0))
    res = fa.run_share([(f"p{i}", 2020) for i in range(50)], 1)
    assert len(calls) == 3 and res.outcomes == {"TIMEOUT": 3, "NOT_TESTED": 47}


class FakeDb:
    def __init__(self, rows):
        self.rows, self.closed, self.sql = rows, False, ""

    def fetch(self, sql, ids, binds=None):
        self.sql = sql
        return ["REF", "YR"], self.rows

    def close(self):
        self.closed = True


def test_report_has_counts_only_and_database_is_closed(tmp_path, monkeypatch):
    rows = [(unc("nscims01", "PC", "TESTPATIENT_1970-01-15.pdf"), "2019")] * 4 + [(unc("other", "X", "TESTPATIENT.pdf"), "2020")]
    db = FakeDb(rows)
    monkeypatch.setattr(fa, "check_file", lambda p, t: ("OK", 1048576))
    monkeypatch.setattr(fa, "SHARES", SHARES)
    assert fa.main(["--out", str(tmp_path), "--per-share", "3"], db=db) == 0
    text = next(tmp_path.glob("file_access_*.txt")).read_text(encoding="utf-8")
    assert db.closed and "TESTPATIENT" not in text and "1970" not in text
    assert "tested 3" in text and "OK 3" in text                            # PC
    assert "no references in the sample" in text                            # READDOCS1$


def test_exit_code_1_when_files_cannot_be_read(tmp_path, monkeypatch):
    monkeypatch.setattr(fa, "SHARES", SHARES)
    monkeypatch.setattr(fa, "check_file", lambda p, t: ("DENIED", 0))
    assert fa.main(["--out", str(tmp_path)], db=FakeDb([(unc("nscims01", "PC", "a.pdf"), "2019")])) == 1


def test_query_is_read_only_oracle_11g_without_binds():
    sql = fa.SAMPLE_SQL.upper()
    assert sql.lstrip().startswith("WITH")
    assert not any(w in sql for w in ("FETCH FIRST", "LATERAL", " APPLY", "UPDATE ", "DELETE "))
    assert ":" not in fa.SAMPLE_SQL and "&" not in fa.SAMPLE_SQL
