"""Client feedback 2026-11-24: location of care cannot decide what belongs to the practice (patients are registered at the
shared ALL / MASS locations; documents sit at several locations). Documents are the practice's when a practice user OWNS
or SIGNED them (user allowlist from the EHR_A7 worksheet). Text checks only - no database.
python -m pytest ehr_bridge/tests/test_ownership_rules.py -q"""
from __future__ import annotations

import re
from pathlib import Path

PACK = Path(__file__).resolve().parents[2] / "sql" / "oregon_migration_queries"
SEG, ALL, AUDIT = PACK / "3_ehr_extract", PACK / "3_ehr_extract_all_patients", PACK / "4_ehr_audit"


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def statements(sql: str) -> list[str]:
    body = re.sub(r"--[^\n]*", "", re.sub(r"/\*.*?\*/", "", sql, flags=re.S))
    return [s for s in (p.strip() for p in body.split(";")) if s]


def test_documents_are_owned_through_the_user_allowlist_not_the_location():
    for folder in (SEG, ALL):
        sql = text(folder / "EHR_S09_documents_index.sql")
        assert "SELECT PVID FROM ML.USR WHERE PVID IN (NULL))" in sql                  # placeholder until A7 is signed off
        assert "LEFT JOIN ona ow      ON ow.PVID = d.USRID" in sql                     # owner = responsible user
        assert "LEFT JOIN ona sg      ON sg.PVID = d.PUBUSER" in sql                   # signer
        assert "START WITH LOCID IN (-1)" not in sql and "location_owned" not in sql
        assert "WHEN os.n > 0 AND ow.PVID IS NULL AND sg.PVID IS NULL AND ad.SDID IS NULL THEN 'N'" in sql
        assert "THEN 'document not owned or signed by a practice user'" in sql


def test_placeholders_can_never_match_a_row():
    """2026-11-25: users -1, -2 and -3 are real active users in this EHR, so the old placeholder IN (-1) was a signed-off list
    of one system user and left out almost every document. IN (NULL) is never true in Oracle."""
    for folder in (SEG, ALL, AUDIT):
        for f in folder.glob("*.sql"):
            code = " ".join(statements(text(f)))
            assert not re.search(r"IN\s*\(\s*-\d", code), f.name


def test_documents_report_which_condition_made_them_ours():
    sql = text(SEG / "EHR_S09_documents_index.sql")
    assert ("CASE WHEN os.n = 0 THEN 'UNCONFIRMED' WHEN ow.PVID IS NOT NULL AND sg.PVID IS NOT NULL THEN 'BOTH'\n"
            "       WHEN ow.PVID IS NOT NULL THEN 'OWNER' WHEN sg.PVID IS NOT NULL THEN 'SIGNER'\n"
            "       WHEN ad.SDID IS NOT NULL THEN 'ADDENDUM' ELSE 'N' END AS practice_owned,") in sql


def test_documents_query_has_no_ampersand():
    for folder in (SEG, ALL):
        assert "&" not in text(folder / "EHR_S09_documents_index.sql")


def test_patient_scope_flags_home_locations_other_than_all_and_mass():
    for folder in (SEG, ALL):
        sql = text(folder / "EHR_S00_patient_scope.sql")
        assert "WHERE UPPER(TRIM(ABBREVNAME)) IN ('ALL', 'MASS') OR UPPER(TRIM(NAME)) IN ('ALL', 'MASS'))" in sql
        assert "CASE WHEN pat.HOMELOCATION IN (SELECT LOCID FROM shared) THEN 'Y' ELSE 'N' END AS home_location_expected," in sql
        assert "home_location_owned" not in sql and "UNCONFIRMED" not in sql and "LOCID IN (-1)" not in sql


def test_user_worksheet_audit_is_counts_and_staff_names_only():
    sql = text(AUDIT / "EHR_A7_document_users.sql")
    stmts = statements(sql)
    assert len(stmts) == 2
    worksheet, homes = stmts
    for col in ("docs_owned_ours", "docs_signed_ours", "docs_all_patients", "our_share_pct", "patients_ours", "ours_y_n"):
        assert col in worksheet, col
    assert "GROUP BY" in worksheet and "GROUP BY" in homes
    for s in stmts:                                       # no patient-level column may be selected
        for banned in ("LASTNAME || ', ' || p.", "DATEOFBIRTH", "PATIENTID", "EXTERNALID AS", "SUMMARY", "p.FIRSTNAME"):
            assert banned not in s, banned
        assert "ML.JOBTITLE" not in s                     # not in the read-only grant: the job title comes from DOCUMENT
    assert "expected_y_n" in homes and "patients" in homes


def test_every_audit_statement_is_read_only():
    for f in sorted(AUDIT.glob("EHR_A*.sql")):
        for s in statements(text(f)):
            assert re.match(r"(WITH|SELECT)\b", s), f"{f.name}: {s[:40]}"
            assert not re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|GRANT|TRUNCATE)\b", s), f.name


def test_other_practice_documents_with_an_ona_addendum_move_with_it():
    """Client answer #37 (12/28 call, chat): other practices' documents that carry a signed ONA addendum - "If attached, keep
    attached. Bring both." The parent moves (practice_owned ADDENDUM) and its addendum text / files with it."""
    for folder in (SEG, ALL):
        for name in ("EHR_S09_documents_index.sql", "EHR_S11_attached_files.sql"):
            sql = text(folder / name)
            assert "oadd AS (" in sql and "am.category = 'APPEND'" in sql and "a.STATUS = 'S'" in sql, name
            assert "(a.USRID IN (SELECT PVID FROM ona) OR a.PUBUSER IN (SELECT PVID FROM ona))" in sql, name
            assert "LEFT JOIN oadd ad     ON ad.SDID = d.SDID" in sql, name
            assert "WHEN ad.SDID IS NOT NULL THEN 'ADDENDUM'" in sql, name
            assert "AND ow.PVID IS NULL AND sg.PVID IS NULL AND ad.SDID IS NULL THEN 'N'" in sql, name
