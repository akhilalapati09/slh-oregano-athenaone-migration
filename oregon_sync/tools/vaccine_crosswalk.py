"""athenaFlow vaccine route / site / units (free text) -> the values of athena's Immunization spec (C3, confirmed 12/14).

Each function returns the athena value, "" for an empty input, or None when athena has no value with the SAME meaning: the
caller then leaves the column blank and keeps the original text in the vaccine note. Nothing is guessed - 'L arm' is not sent
as 'Arm, Left Upper' and 'L leg' has no athena site. A more exact source ('L upper thigh') goes to the broader site."""
from __future__ import annotations

import re

_ROUTES = {"im": "IM", "im intramuscular injection": "IM", "sc": "SQ", "sq": "SQ", "sub-q": "SQ", "subcutaneous": "SQ",
           "po": "PO", "id": "ID", "intradermal": "ID", "c38238": "ID",                 # C38238 = NCI code for intradermal
           "intranasal": "NS", "in": "NS"}                                  # 'IN' is IN VITRO at athena; all 146 rows are CVX 149
_UNITS = {"ml": "mL", "cc": "mL"}
_WHOLE_SITES = {**dict.fromkeys(("oral", "po", "mouth"), "ORAL"), **dict.fromkeys(("nasal", "nose", "intranasal"), "NASAL"),
                "ruoq gluteus": "BUTTOCK, R", "luoq gluteus": "BUTTOCK, L"}
_PARTS = {"deltoid": "DELTOID", "thigh": "THIGH", "forearm": "FOREARM", "buttock": "BUTTOCK", "vast lat": "VL"}
_SIDED = re.compile(rf"(l|left|r|right) (?:(?:upper|middle|lower|ant) )?({'|'.join(_PARTS)})")

ROUTE_VALUES = frozenset(_ROUTES.values())
UNIT_VALUES = frozenset(_UNITS.values())
SITE_VALUES = frozenset(_WHOLE_SITES.values()) | {f"{p}, {side}" for p in _PARTS.values() for side in "LR"}


def _key(raw: str) -> str:
    return " ".join((raw or "").lower().split())


def route(raw: str) -> str | None:
    key = _key(raw)
    return _ROUTES.get(key) if key else ""


def units(raw: str) -> str | None:
    key = _key(raw)
    return _UNITS.get(key) if key else ""


def site(raw: str) -> str | None:
    key = _key(raw)
    if not key:
        return ""
    m = _SIDED.fullmatch(key)
    return f"{_PARTS[m.group(2)]}, {m.group(1)[0].upper()}" if m else _WHOLE_SITES.get(key)
