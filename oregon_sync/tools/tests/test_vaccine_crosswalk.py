"""Unit tests for oregon_sync/tools/vaccine_crosswalk.py: athenaFlow vaccine route / site / units -> athena values."""
from __future__ import annotations

from pathlib import Path

import pytest

from oregon_sync.tools import vaccine_crosswalk as vx

SPEC = Path(r"C:\Users\lovin\Akhil\Jobs\Nimbus\SpecFiles\Immunization Specifications.xlsx")


@pytest.mark.parametrize(("raw", "want"), [
    ("IM", "IM"), ("IM Intramuscular injection", "IM"), ("SC", "SQ"), ("Sub-Q", "SQ"), ("subcutaneous", "SQ"), ("PO", "PO"),
    ("Intranasal", "NS"), ("IN", "NS"), ("Intradermal", "ID"), ("C38238", "ID"), ("G-tube", None), ("", "")])
def test_route(raw, want):                       # 'IN' is athena's IN VITRO: here it is always the nasal flu vaccine
    assert vx.route(raw) == want


@pytest.mark.parametrize(("raw", "want"), [
    ("L deltoid", "DELTOID, L"), ("Right Deltoid", "DELTOID, R"), ("L upper deltoid", "DELTOID, L"),
    ("R middle thigh", "THIGH, R"),
    ("L ant thigh", "THIGH, L"), ("left forearm", "FOREARM, L"), ("left buttock", "BUTTOCK, L"), ("RUOQ gluteus", "BUTTOCK, R"),
    ("L vast lat", "VL, L"), ("nose", "NASAL"), ("Intranasal", "NASAL"), ("NASAL ", "NASAL"), ("mouth ", "ORAL"), ("Po", "ORAL"),
    ("", "")])
def test_site(raw, want):
    assert vx.site(raw) == want


@pytest.mark.parametrize("raw", ["L arm", "R leg", "bilat thigh", "RT", "12/17/2012", "g-tube", "l t", "UJ179AAAL thigh"])
def test_a_site_without_the_same_meaning_in_athena_is_never_guessed(raw):
    assert vx.site(raw) is None


@pytest.mark.parametrize(("raw", "want"), [("ml", "mL"), ("ML", "mL"), ("cc", "mL"), ("puff", None), ("", "")])
def test_units(raw, want):
    assert vx.units(raw) == want


@pytest.mark.skipif(not SPEC.exists(), reason="athena spec folder not on this machine")
@pytest.mark.parametrize(("sheet", "column", "values"), [
    ("Immunization Routes", 1, vx.ROUTE_VALUES), ("Immunization Sites", 1, vx.SITE_VALUES),
    ("Immunization Units", 0, vx.UNIT_VALUES)])
def test_every_value_we_send_is_in_the_athena_list(sheet, column, values):
    openpyxl = pytest.importorskip("openpyxl")
    ws = openpyxl.load_workbook(SPEC, read_only=True)[sheet]
    assert set(values) <= {str(r[column]).strip() for r in ws.iter_rows(min_row=2, values_only=True) if r[column]}
