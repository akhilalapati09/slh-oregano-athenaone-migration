"""Each PM query file reads only the database it says it runs on, and stops with a clear message elsewhere.
PM database = dbo.* only; migration database = xform.* / ref.* only.   python -m pytest etl/tests/test_pm_audit_target.py -q"""
from __future__ import annotations

import re
from pathlib import Path

PACK = Path(__file__).resolve().parents[2] / "sql" / "oregon_migration_queries"
PM_DB_FILES = sorted((PACK / "1_pm_extract").glob("PM_E*.sql")) + [
    PACK / "2_pm_audit" / f for f in ("PM_A1_facility_scope.sql", "PM_A3_id_spaces.sql", "PM_A4_appointment_results.sql")]
MIGRATION_DB_FILES = [PACK / "2_pm_audit" / "PM_A2_ehr_link.sql"]


def code(path: Path) -> str:
    text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
    return re.sub(r"--[^\n]*", "", text)


def test_pm_database_files_never_read_migration_tables():
    for f in PM_DB_FILES:
        assert not re.search(r"\b(xform|ref|src|out|etl)\.\w+", code(f), re.I), f.name


def test_migration_database_files_never_read_pm_tables():
    for f in MIGRATION_DB_FILES:
        assert "dbo." not in code(f), f.name


def test_audit_files_stop_with_a_clear_message_on_the_wrong_database():
    for f in PM_DB_FILES[-3:] + MIGRATION_DB_FILES:
        assert re.search(r"IF OBJECT_ID\(.*?\n?\s*THROW 50001, 'Wrong database", code(f), re.S), f.name
