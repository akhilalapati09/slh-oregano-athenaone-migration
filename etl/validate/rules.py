"""Pure validation rules for athena load files (no I/O). Formats follow the athena import specifications:
dates MM/DD/YYYY, sex M/F/U (or Male/Female/Unknown), phone 7 or 10 digits, 2-letter state, 5 or 9 digit ZIP,
start time HH:MI AM/PM or HH24MI or HH24:MI, duration in whole minutes; NPI = 10 digits with the Luhn check digit.
Documents (document_issues): Document Date/Time MM/DD/YYYY HH24:MI and not in the future, category from athena's list, link
s3://bucket/key with an accepted file type, no label for the categories athena keeps without labels."""
from __future__ import annotations

import datetime
import re

from .spec import Spec

EXTRA_HEADER = re.compile(r"^(Record Number Category|Client Record Number) \d+$")   # extra custom field pairs (spec allows)
TIME = re.compile(r"^((0?[1-9]|1[0-2]):[0-5]\d ?[AaPp][Mm]|([01]\d|2[0-3]):?[0-5]\d)$")
DOC_DATETIME = re.compile(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}")
DOC_LINK = re.compile(r"^s3://[a-z0-9.-]+/.+\.(pdf|tif|tiff|bmp|png|jpg|jpeg|gif)$", re.IGNORECASE)
DOC_BUCKET = re.compile(r"^s3://[a-z0-9.-]+/")       # bucket names are lower case: checked case-sensitively
NO_LABEL_CATEGORIES = ("Encounter", "Medical Record", "Coversheet", "Cover Sheet", "Prescription")


def npi_valid(npi: str) -> bool:
    """CMS NPI check digit: Luhn over '80840' + the first 9 digits."""
    if not re.fullmatch(r"\d{10}", npi or ""):
        return False
    total = 0
    for i, ch in enumerate(reversed("80840" + npi[:9])):
        d = int(ch) * (2 if i % 2 == 0 else 1)
        total += d - 9 if d > 9 else d
    return (10 - total % 10) % 10 == int(npi[9])


def _date_ok(v: str) -> bool:
    try:
        return bool(re.fullmatch(r"\d{2}/\d{2}/\d{4}", v)) and datetime.datetime.strptime(v, "%m/%d/%Y") is not None
    except ValueError:
        return False


def document_datetime(v: str) -> datetime.datetime | None:
    """'MM/DD/YYYY HH24:MI' -> datetime, else None."""
    try:
        return datetime.datetime.strptime(v, "%m/%d/%Y %H:%M") if DOC_DATETIME.fullmatch(v) else None
    except ValueError:
        return None


def format_issue(column: str, value: str) -> str | None:
    v = (value or "").strip()
    if not v:
        return None
    if v.upper() == "NULL":
        return "NULL_TEXT_IN_NAME" if "name" in column.lower() else "LITERAL_NULL"
    c = column.lower()
    if c == "document date/time":
        return None if document_datetime(v) else "BAD_DATETIME"
    if "dob" in c or "date" in c:
        return None if _date_ok(v) else "BAD_DATE"
    if c.endswith("sex"):
        return None if v.upper() in ("M", "F", "U", "MALE", "FEMALE", "UNKNOWN") else "BAD_SEX"
    if "phone" in c:
        return None if len(re.sub(r"\D", "", v)) in (7, 10) else "BAD_PHONE"
    if c.endswith("state") or c == "state or province":
        return None if re.fullmatch(r"[A-Za-z]{2}", v) else "BAD_STATE"
    if "zip" in c:
        return None if re.fullmatch(r"\d{5}(-?\d{4})?", v) else "BAD_ZIP"
    if c == "start time":
        return None if TIME.fullmatch(v) else "BAD_TIME"
    if c == "duration":
        return None if v.isdigit() else "BAD_INTEGER"
    if "npi" in c:
        return None if npi_valid(v) else "BAD_NPI"
    return None


def document_issues(row: dict[str, str], categories: set[str], now: datetime.datetime) -> list[tuple[str, str]]:
    """athena Documents rules beyond the spec columns (blank values are left to the Required check)."""
    out = []
    when = document_datetime((row.get("Document Date/Time") or "").strip())
    if when and when > now:
        out.append(("Document Date/Time", "FUTURE_DATE"))
    category = (row.get("Document Category") or "").strip()
    if category and category not in categories:
        out.append(("Document Category", "BAD_CATEGORY"))
    link = (row.get("Document Link") or "").strip()
    if link and not (DOC_LINK.match(link) and DOC_BUCKET.match(link)):
        out.append(("Document Link", "BAD_LINK"))
    if (row.get("Document Label") or "").strip() and category.startswith(NO_LABEL_CATEGORIES):
        out.append(("Document Label", "LABEL_NOT_ALLOWED"))
    return out


def header_issues(actual: list[str], spec: Spec) -> list[str]:
    issues = [f"MISSING: {h}" for h in spec.headers if h not in actual]
    issues += [f"UNEXPECTED: {h}" for h in actual if h not in spec.headers and not EXTRA_HEADER.match(h)]
    present = [h for h in actual if h in spec.headers]
    expected = [h for h in spec.headers if h in actual]
    if present != expected:
        i = next(i for i, (a, b) in enumerate(zip(present, expected)) if a != b)
        issues.insert(0, f"ORDER: position {i + 1} is '{present[i]}', athena expects '{expected[i]}'")
    return issues


# athena converts these words to a 1-letter code itself ('active' -> 'a'), so the spec's max length applies after conversion
CONVERTED = {"Patient Status"}


def row_issues(row: dict[str, str], spec: Spec, lookups: dict[str, set[str]] | None = None) -> list[tuple[str, str]]:
    """lookups: athena 'name or ID' columns -> the athena values our crosswalks map to. A value outside that set is the PM
    name passed through unmapped (athena: mapping error). Length is not checked on lookup columns (athena takes a name or ID)."""
    lookups = lookups or {}
    out = []
    for col, rule in spec.columns.items():
        if col not in row:
            continue
        v = (row[col] or "").strip()
        if not v:
            if rule.requirement == "Required":
                out.append((col, "REQUIRED_BLANK"))
            continue
        if col in lookups:
            if v not in lookups[col]:
                out.append((col, "UNMAPPED_PM_VALUE"))
            continue
        if rule.max_len and len(v) > rule.max_len and col not in CONVERTED:
            out.append((col, "TOO_LONG"))
        issue = format_issue(col, v)
        if issue:
            out.append((col, issue))
    return out
