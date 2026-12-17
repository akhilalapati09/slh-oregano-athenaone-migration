"""Unit tests for oregon_sync/tools/ona_scope.py: which problems and medications are ONA's. SYNTHETIC data only."""
from __future__ import annotations

from pathlib import Path

import pytest

from oregon_sync.tools import ona_scope as os_

SCOPE = os_.OnaScope(frozenset({"TESTDOC, ONA"}), {"PM1": frozenset({"G43", "Z99"})})


@pytest.mark.parametrize(("location", "user", "want"), [
    ("Oregon Neurology Associates", "", True), ("Oregon Neurology Associates-FLOR", "ELSE, X", True), ("NA Study", "", True),
    ("Test Urology", "TESTDOC, ONA", True), ("Test Urology", "ELSE, X", False), ("", "", False),
    ("Sacred Heart Riverbend Center OP", "ELSE, X", False)])         # the name exists under several practices
def test_entered_by_ona(location, user, want):
    assert SCOPE.entered({"src_entered_location": location, "src_signed_by": user}) is want


@pytest.mark.parametrize(("pm_id", "code", "want"), [
    ("PM1", "G43.909", True), ("PM1", "G43.1", True), ("PM1", "g43", True), ("PM1", "G40.1", False), ("PM2", "G43.909", False),
    ("PM1", "", False)])
def test_billed_by_ona_matches_the_same_patient_on_the_icd10_category(pm_id, code, want):
    assert SCOPE.billed(pm_id, code) is want


def _billed(tmp_path: Path, *rows: str) -> Path:
    path = tmp_path / "billed.csv"
    path.write_text("\n".join(["Record Number Category,Client Record Number,Diagnosis Codes", *rows]) + "\n", encoding="utf-8")
    return path


def test_read_billed_keeps_icd10_categories_only(tmp_path):          # 346.90, E849.0 are ICD-9; '???' is a PM placeholder
    got = os_.read_billed(_billed(tmp_path, "Legacy Patient ID,PM1,G43.909;346.90;E849.0;???", "Legacy Patient ID,PM1,Z99;g20",
                                  "Other,PM3,G20", "Legacy Patient ID,PM2,"))
    assert got == {"PM1": frozenset({"G43", "Z99", "G20"})}


def test_inputs_without_usable_rows_are_refused(tmp_path):
    users = tmp_path / "u.csv"
    users.write_text("signed_by\n", encoding="utf-8")
    for code, call in (("BILLED_DX_EMPTY", lambda: os_.read_billed(_billed(tmp_path))),
                       ("ONA_USERS_EMPTY", lambda: os_.read_users(users))):
        with pytest.raises(os_.ScopeError) as err:
            call()
        assert err.value.code == code


def test_a_file_without_the_expected_columns_is_refused(tmp_path):
    path = tmp_path / "x.csv"
    path.write_text("A,B\n1,2\n", encoding="utf-8")
    for call in (os_.read_billed, os_.read_users):
        with pytest.raises(os_.ScopeError) as err:
            call(path)
        assert err.value.code == "MISSING_COLUMNS"
