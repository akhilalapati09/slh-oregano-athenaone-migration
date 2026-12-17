"""Which problems and medications on a shared athenaFlow chart are ONA's (C1 / C2 of the 'For Sam 12-14' sheet).

Entered by ONA = entered in a note at an ONA location, or by an ONA user. Billed by ONA = the same patient has the problem's
ICD-10 category (first three characters, so the exact code too) on an ONA visit in PM. ICD-9 codes are not used.
The two input files are local work files: the user file holds staff names and the billing file is PHI - never in the repo."""
from __future__ import annotations

import csv
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

# NA and those of its child locations whose name belongs to ONA only (report Q27A). Hospital names such as 'Sacred Heart
# Riverbend Center OP' also exist under other practices, and the extract has only the name: there the user decides.
ONA_LOCATIONS = frozenset({"Oregon Neurology Associates", "Oregon Neurology Associates Springfield",
                           "Oregon Neurology Associates Therapy", "Oregon Neurology Associates-FLOR",
                           "Oregon Neurology Associates-SPFLD", "Oregon Neurology Associates-old", "NA Study"})
_ICD10 = re.compile(r"([A-Z]\d[0-9A-Z])(\.[0-9A-Z]+)?")


class ScopeError(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code


def icd10_category(code: str) -> str:
    """'G43.909' -> 'G43'; '' for anything that is not an ICD-10 code."""
    m = _ICD10.fullmatch((code or "").strip().upper())
    return m.group(1) if m else ""


@dataclass(frozen=True)
class OnaScope:
    users: frozenset[str]                       # 'LAST, FIRST' as the extract writes src_signed_by
    billed_categories: dict[str, frozenset[str]]        # PM patient id -> ICD-10 categories billed by ONA

    def entered(self, row: dict[str, str]) -> bool:
        return row.get("src_entered_location", "").strip() in ONA_LOCATIONS or row.get("src_signed_by", "").strip() in self.users

    def billed(self, pm_id: str, icd10: str) -> bool:
        category = icd10_category(icd10)
        return bool(category) and category in self.billed_categories.get(pm_id, frozenset())


def _rows(path: Path, *columns: str) -> Iterator[dict[str, str]]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in columns if c not in (reader.fieldnames or [])]
        if missing:
            raise ScopeError("MISSING_COLUMNS", f"{path.name} lacks {', '.join(missing)}")
        yield from reader


def read_billed(path: Path) -> dict[str, frozenset[str]]:
    """Stage 1 encounter_history.csv (every visit billed by ONA in PM; codes separated by ';')."""
    found: dict[str, set[str]] = {}
    for row in _rows(path, "Record Number Category", "Client Record Number", "Diagnosis Codes"):
        if row["Record Number Category"] != "Legacy Patient ID":
            continue
        categories = {icd10_category(c) for c in row["Diagnosis Codes"].split(";")} - {""}
        if categories:
            found.setdefault(row["Client Record Number"].strip(), set()).update(categories)
    if not found:
        raise ScopeError("BILLED_DX_EMPTY", f"{path.name}: no ICD-10 code billed to a 'Legacy Patient ID'")
    return {pm_id: frozenset(categories) for pm_id, categories in found.items()}


def read_users(path: Path) -> frozenset[str]:
    users = frozenset(row["signed_by"].strip() for row in _rows(path, "signed_by")) - {""}
    if not users:
        raise ScopeError("ONA_USERS_EMPTY", f"{path.name}: no names")
    return users
