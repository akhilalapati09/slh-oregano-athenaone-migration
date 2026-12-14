"""Unit tests for ehr_bridge/segment_test.py (pure parts only: SQL file handling, metrics, report). Synthetic data only.
   python -m pytest ehr_bridge/tests -q"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import segment_test as st  # noqa: E402

SQL = """/* header ; with a semicolon */
-- Query A. thing
WITH x AS (SELECT 1 AS a FROM dual)  -- trailing ; comment
SELECT /*csv*/ TO_CHAR(SYSDATE, 'HH24:MI') AS t, LISTAGG(n, '; ') AS l
  FROM x WHERE id = :pm_patient_id;

-- Query B. lookup
SELECT 'Hospital History & Physical' AS d FROM dual;
"""


def test_statements_split_on_terminators_not_inside_literals_or_comments():
    stmts = st.statements(SQL)
    assert len(stmts) == 2
    assert stmts[0].startswith("WITH x AS") and stmts[0].endswith(":pm_patient_id")
    assert "'; '" in stmts[0] and "--" not in stmts[0] and "/*" not in stmts[0]
    assert stmts[1] == "SELECT 'Hospital History & Physical' AS d FROM dual"


def test_binds_ignore_colons_inside_string_literals():
    stmts = st.statements(SQL)
    assert st.binds(stmts[0]) == {"pm_patient_id"}
    assert st.binds(stmts[1]) == set()


@pytest.mark.parametrize("value,ok", [("1000234", True), ("AB-12", True), ("", False), ("1' OR '1'='1", False),
                                      ("9" * 21, False)])
def test_pm_id_validation(value, ok):
    assert st.valid_pm_id(value) is ok


COLS = ["Client Record Number 1", "Last Name", "DOB", "Problem Code Type", "Problem Code", "Start Date",
        "src_ehr_mrn", "include_flag", "exclude_reason"]
ROWS = [  # synthetic
    ("1000001", "TESTA", "01/02/1980", "SNOMED", "38341003", "03/04/2020", "100-T", "Y", None),
    ("1000001", "TESTA", "01/02/1980", None, None, "2020-03-04", "100-T", "N", "uncoded - Notesfield PROBLEMLIST"),
    ("1000001", "TESTA", "01/02/1980", "ICD-10", None, None, "100-T", "Y", None),
]


def test_metrics_count_flags_reasons_required_blanks_and_bad_dates():
    m = st.metrics("EHR_S01_problems.sql", COLS, ROWS, frozenset({"uncoded - Notesfield PROBLEMLIST"}))
    assert m["rows"] == 3
    assert m["include"] == {"Y": 2, "N": 1}
    assert m["reasons"] == {"uncoded - Notesfield PROBLEMLIST": 1}
    assert m["required_blank"] == {"Problem Code": 1}          # only included rows are checked
    assert m["bad_dates"] == {"Start Date": 1}                  # '2020-03-04' is not MM/DD/YYYY
    assert m["values"]["Problem Code Type"] == {"SNOMED": 1, "ICD-10": 1, "(blank)": 1}


def test_metrics_never_keep_free_text_or_identifier_values():
    m = st.metrics("EHR_S01_problems.sql", COLS, ROWS)
    flat = repr(m)
    for phi in ("TESTA", "1000001", "100-T", "01/02/1980", "38341003"):
        assert phi not in flat


def test_reasons_not_written_in_the_query_are_masked():
    m = st.metrics("EHR_S01_problems.sql", COLS, ROWS)          # no known reasons -> never echo the text
    assert m["reasons"] == {"(other)": 1}


def test_literals_are_read_from_the_query_text():
    sql = "SELECT CASE WHEN x THEN 'no CVX code - Notesfield VACCINELIST' END, 'it''s' FROM t"
    assert st.literals(sql) == {"no CVX code - Notesfield VACCINELIST", "it's"}


def test_metrics_report_missing_athena_columns():
    m = st.metrics("EHR_S01_problems.sql", ["Last Name", "include_flag"], [("X", "Y")])
    assert "Problem Code" in m["missing_columns"]


def test_merge_adds_up_per_patient_metrics():
    a = st.metrics("EHR_S01_problems.sql", COLS, ROWS[:1])
    b = st.metrics("EHR_S01_problems.sql", COLS, ROWS[1:])
    total = st.merge([a, b])
    assert total["rows"] == 3 and total["patients_with_rows"] == 2 and total["include"] == {"Y": 2, "N": 1}


def test_report_contains_no_identifiers_and_flags_errors():
    seg = {"file": "EHR_S01_problems.sql", "status": "ERROR", "error": "ORA-00942: table or view does not exist",
           "seconds": [0.4], "metrics": st.merge([])}
    text = st.render({"started": "2026-11-20 10:00", "host": "TESTHOST", "patients": 2, "access": [("DOCCONTB", "OK")],
                      "segments": [seg], "documents": None})
    assert "ERROR" in text and "ORA-00942" in text and "1000001" not in text


def test_metrics_find_oracle_upper_cased_unquoted_columns():
    cols = ["Client Record Number 1", "Last Name", "DOB", "Problem Code Type", "Problem Code", "INCLUDE_FLAG",
            "EXCLUDE_REASON"]
    m = st.metrics("EHR_S01_problems.sql", cols, [("1", "X", "01/01/2000", None, None, "N", "uncoded - x")],
                   frozenset({"uncoded - x"}))
    assert m["include"] == {"N": 1} and m["reasons"] == {"uncoded - x": 1}


def test_every_real_query_file_splits_into_the_expected_statements():
    pack = st.PACK
    expected = {"EHR_S05_vitals.sql": 2, "EHR_S06_social_history.sql": 2, "EHR_S10_document_text_and_audit_trail.sql": 4}
    for f in sorted((pack / "3_ehr_extract").glob("*.sql")):
        stmts = st.statements(f.read_text(encoding="utf-8"))
        assert len(stmts) == expected.get(f.name, 1), f.name
        assert all(s.upper().startswith(("WITH", "SELECT")) for s in stmts), f.name
        bind_sets = [st.binds(s) for s in stmts]
        assert bind_sets[0] == ({"sdid"} if f.name.startswith("EHR_S10") else {"pm_patient_id"}), f.name
    assert len(st.statements((pack / "4_ehr_audit" / "EHR_A0_access_check.sql").read_text(encoding="utf-8"))) == 5


class FakeCursor:
    """Answers any segment query with 2 synthetic rows shaped like the real columns (names parsed from the SQL)."""
    def __init__(self):
        self.arraysize, self.description, self._rows = 0, None, []

    def execute(self, stmt, params=None):
        if stmt.startswith("SET TRANSACTION"):
            return
        if "AS tbl" in stmt:
            self.description, self._rows = [("TBL",), ("READABLE",)], [("X", 1)]
        elif "DBMS_RANDOM" in stmt:
            self.description, self._rows = [("PM_ID",)], [("1000001",), ("1000002",)]
        elif "chunk_text" in stmt:
            self.description = [(c,) for c in ("DOCUMENT_ID", "IS_ADDENDUM", "PART_DOCUMENT_ID", "PART_DATE", "CHUNK_NO",
                                                "CHUNKS", "OVERSIZE_FLAG", "CHUNK_TEXT")]
            self._rows = [(1, 0, 1, "01/01/2024 10:00", 1, 1, "N", "{\rtf1 SECRETNOTE}")]
        elif "DOCCONTB" in stmt:
            self.description, self._rows = [(c,) for c in ("A", "B", "ACTION", "D", "E", "F")], \
                [(1, "01/01/2024", "Final signature", "DR SECRET", "Txt", None)]
        else:
            names = re.findall(r'AS "([^"]+)"|AS ([a-z_]+)\s*(?:,|$)', stmt, re.M)
            cols = [q or u.upper() for q, u in names]
            self.description = [(c,) for c in cols]
            row = tuple(42 if c == "SRC_DOCUMENT_ID" else "Y" if c == "INCLUDE_FLAG" else "SECRETVALUE" for c in cols)
            self._rows = [row, row]

    def fetchall(self):
        return self._rows


class FakeCon:
    call_timeout = 0
    def cursor(self): return FakeCursor()
    def __enter__(self): return self
    def __exit__(self, *a): return False


import re  # noqa: E402


def test_main_end_to_end_with_fake_database_writes_counts_only(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "oracledb", type(sys)("oracledb"))
    monkeypatch.setattr(st, "connect", lambda *a: FakeCon())
    monkeypatch.setattr(st.getpass, "getpass", lambda *a: "pw-should-not-appear")
    rc = st.main(["--out", str(tmp_path), "--sample", "2"])
    report = next(tmp_path.glob("ona0067_segment_test_*.txt")).read_text(encoding="utf-8")
    assert rc == 0, report
    assert "EHR_S09_documents_index.sql  [OK]" in report and "EHR_S10" in report and "Summary:" in report
    for secret in ("SECRETVALUE", "SECRETNOTE", "DR SECRET", "1000001", "pw-should-not-appear"):
        assert secret not in report


def with_names_equal_to_tables(stmt: str) -> set[str]:
    """WITH element names that equal an ML table the statement reads (ORA-32039 on 11g)."""
    names = {n.upper() for n in re.findall(r"(?:\bWITH|,)\s*([A-Za-z_]\w*)\s+AS\s*\(", stmt)}
    tables = {t.upper() for t in re.findall(r"\bML\.([A-Za-z_]\w*)", stmt)}
    return names & tables


def syntax_newer_than_11g(stmt: str) -> str | None:
    """The first 12c+ construct in the statement (FETCH FIRST / OFFSET ROWS, ON OVERFLOW, LATERAL, APPLY), else None."""
    hit = re.search(r"\bFETCH\s+(FIRST|NEXT)\b|\bOFFSET\s+\d+\s+ROWS?\b|\bON\s+OVERFLOW\b|\bLATERAL\b|"
                    r"\b(CROSS|OUTER)\s+APPLY\b", stmt, re.I)
    return hit.group(0) if hit else None


def test_no_with_name_equals_a_table_it_reads():
    """ORA-32039 on ONA0067 (2026-11-20): a WITH element named like a table it reads (obs -> ML.OBS) is taken as a
    recursive query. Every query in the pack must keep WITH names distinct from the ML tables it references."""
    pack = st.PACK
    for f in sorted(pack.glob("[34]_ehr_*/*.sql")):
        for stmt in st.statements(f.read_text(encoding="utf-8")):
            clash = with_names_equal_to_tables(stmt)
            assert not clash, f"{f.name}: WITH name(s) {clash} equal a table"


def test_queries_avoid_syntax_newer_than_oracle_11g():
    """ONA0067's athenaFlow database behaves like Oracle 11g (ORA-32039 reproduced on 11g, not on 23). Row limits use
    ROWNUM; no 12c+ syntax (FETCH FIRST / OFFSET ROWS, LISTAGG ON OVERFLOW, LATERAL, CROSS/OUTER APPLY)."""
    for f in sorted(st.PACK.glob("[34]_ehr_*/*.sql")):
        for stmt in st.statements(f.read_text(encoding="utf-8")):
            hit = syntax_newer_than_11g(stmt)
            assert not hit, f"{f.name}: '{hit}' is not Oracle 11g syntax"


def test_code_filters_match_the_values_the_database_really_holds():
    """2026-11-25 (EHR_A6): IMMUNIZATION.INACTIVE is N / Y, not 0 / 1; problem qualifiers are mixed case ('Fh of')."""
    for folder in ("3_ehr_extract", "3_ehr_extract_all_patients"):
        for f in sorted((st.PACK / folder).glob("EHR_S0*.sql")):
            sql = re.sub(r"/[*].*?[*]/", "", f.read_text(encoding="utf-8"), flags=re.S)
            assert not re.search(r"\b\w+[.]QUALIFIER\s*(=|<>|IN\b|NOT IN\b)", sql), f.name     # only UPPER(TRIM(...)) is compared
        s04 = (st.PACK / folder / "EHR_S04_immunizations.sql").read_text(encoding="utf-8")
        assert "NVL(i.INACTIVE, 'N') IN ('N', '0')" in s04 and "NVL(i.WASGIVEN, '-') <> 'Y'" in s04


def test_medications_leave_out_deleted_and_filed_in_error_rows():
    """2026-11-25 (EHR_A9): MEDICATE.CHANGE also holds 26 (= 16 deleted + 10 filed in error), not in the dictionary."""
    for folder in ("3_ehr_extract", "3_ehr_extract_all_patients"):
        sql = (st.PACK / folder / "EHR_S02_medications.sql").read_text(encoding="utf-8")
        assert "m.CHANGE NOT IN (10, 11, 12, 16, 26))" in sql


def test_current_row_audit_is_counts_only_and_reads_current_rows():
    sql = (st.PACK / "4_ehr_audit" / "EHR_A10_current_rows_allergies.sql").read_text(encoding="utf-8")
    stmts = st.statements(sql)
    assert len(stmts) == 3
    for s in stmts:
        assert "XID = 1e35" in s and "GROUP BY" in s and not st.binds(s), s[:60]
    assert "HAVING COUNT(DISTINCT" in stmts[2] and ">= 11" in stmts[2]              # no rare free text
    assert not re.search(r"LASTNAME|FIRSTNAME|DATEOFBIRTH|PATIENTID|EXTERNALID(?!SPACE)", " ".join(stmts))


def test_removed_items_audit_is_counts_only():
    sql = (st.PACK / "4_ehr_audit" / "EHR_A11_removed_items.sql").read_text(encoding="utf-8")
    stmts = st.statements(sql)
    assert len(stmts) == 3
    for s in stmts:
        assert "GROUP BY" in s and not st.binds(s) and s.count("UNION ALL") == 2, s[:60]
        head = s[s.index("/*csv*/") if "/*csv*/" in s else s.upper().index("SELECT"):]
        assert "COUNT(" in head
    assert not re.search(r"LASTNAME|FIRSTNAME|DATEOFBIRTH|PATIENTID|EXTERNALID\b", " ".join(stmts))


@pytest.mark.parametrize("name,table,key", [("EHR_S01_problems.sql", "PROBLEM", "SPRID"),
                                            ("EHR_S03_allergies.sql", "ALLERGY", "AID")])
def test_removed_items_are_returned_but_held_for_the_client(name, table, key):
    """2026-11-25 (EHR_A11): a removed item ends on a CHANGE 0 row that has no newer row, so the current-row rule missed
    868,960 medications, 87,293 problems and 8,836 allergies. They come back inactive, include_flag ASK (README D2)."""
    for folder in ("3_ehr_extract", "3_ehr_extract_all_patients"):
        sql = re.sub(r"/[*].*?[*]/", "", (st.PACK / folder / name).read_text(encoding="utf-8"), flags=re.S)
        assert re.search(rf"LEFT JOIN ML[.]{table} n ON n[.]{key} = \w+[.]XID AND n[.]PID = \w+[.]PID", sql), name
        assert re.search(rf"\w+[.]CHANGE = 0 AND \w+[.]XID <> 1e35 AND n[.]{key} IS NULL", sql), name
        assert re.search(r"CASE WHEN \w+[.]CHANGE = 0 THEN 0 WHEN \w+[.]STOPDATE IS NULL", sql), name      # never active
        assert re.search(r"CHANGE = 0 THEN 'ASK'", sql), name
        assert "removed from the list - waiting for client decision" in sql, name
        assert "STOPDATE <= SYSDATE THEN TO_CHAR(" in sql, name                                # no year 4700 stop date


def test_appointment_audit_is_counts_only():
    sql = (st.PACK / "4_ehr_audit" / "EHR_A12_appointments.sql").read_text(encoding="utf-8")
    stmts = st.statements(sql)
    assert len(stmts) == 4
    for s in stmts:
        assert "GROUP BY" in s and not st.binds(s) and ("APPTSTATUS = 0" in s or "TASKCLASS IN (8, 18)" in s)
    assert "HAVING COUNT(DISTINCT t.PID) >= 11" in stmts[3]
    assert not re.search(r"PATIENT_NAME|COMMENTS|REASON|LASTNAME|FIRSTNAME|LOGINNAME|[.]EXTERNALID", " ".join(stmts))


def test_removed_medications_load_as_inactive():
    """2026-11-26 client answer D1: removed medications migrate (inactive). Entry errors and uncoded ones stay N."""
    for folder in ("3_ehr_extract", "3_ehr_extract_all_patients"):
        sql = re.sub(r"/[*].*?[*]/", "", (st.PACK / folder / "EHR_S02_medications.sql").read_text(encoding="utf-8"), flags=re.S)
        assert re.search(r"m[.]CHANGE = 0 AND m[.]XID <> 1e35 AND n[.]MID IS NULL", sql)
        assert "CASE WHEN m.CHANGE = 0 THEN 0 WHEN m.STOPDATE IS NULL" in sql                      # never active
        assert "'ASK'" not in sql and "waiting for client decision" not in sql
        assert ("CASE WHEN sdt.DESCRIPTION = 'Filed in Error' THEN 'N'\n       WHEN med.CHANGE = 0 AND med.STOPREASON = 'E' "
                "THEN 'N'\n       WHEN med.MEDCATEGORY = 'N'") in sql


def _no_comments(path: Path) -> str:
    return re.sub(r"/[*].*?[*]/", "", path.read_text(encoding="utf-8"), flags=re.S)


def test_rows_entered_in_a_filed_in_error_note_are_left_out():
    """2026-11-27 probe (encounter proposal 4b): 71 rows sit inside 'Filed in Error' notes (70 vitals, 1 medication)."""
    for folder in ("3_ehr_extract", "3_ehr_extract_all_patients"):
        for name in ("EHR_S02_medications.sql", "EHR_S05_vitals.sql"):
            sql = _no_comments(st.PACK / folder / name)
            assert "LEFT JOIN ML.DOCTYPES sdt ON sdt.DTID = sd.DOCTYPE" in sql, (folder, name)
            assert "WHEN sdt.DESCRIPTION = 'Filed in Error' THEN 'N'" in sql, (folder, name)
            assert "WHEN sdt.DESCRIPTION = 'Filed in Error' THEN 'note filed in error'" in sql, (folder, name)


def _terms(sql: str, cte: str) -> set[str]:
    body = re.search(cte + r" AS \(.*?h\.NAME IN \((.*?)\)\)", sql, flags=re.S).group(1)
    return {x.strip() for x in body.split(",")}


def test_surgical_history_pulls_every_past_surgical_history_observation():
    """Raw pull (user 12/03): the extract takes every surgical-history item; the ETL builder keeps the basics."""
    for folder in ("3_ehr_extract", "3_ehr_extract_all_patients"):
        sql = _no_comments(st.PACK / folder / "EHR_S08_surgical_history.sql")
        assert "UPPER(TRIM(pr.QUALIFIER)) = 'S/P'" in sql and "UNION ALL" in sql
        surg = _terms(sql, "surg")
        assert len(surg) == 31 and {"'PAST SURG HX'", "'CHOLECYSTECT'", "'GYN SURGERY'"} <= surg, folder
        assert not {"'PSH REVIEWED'", "'MASS_LOC'", "'SXANES'", "'SURGEONNAME'"} & surg, folder
        assert "'observation - Notesfield SURGICALHISTORY'" in sql
        assert sql.count("AS src_source") == 2 and "'OBS ' || so.NAME" in sql


def test_social_history_pulls_every_social_term_except_sexual_and_abuse_history():
    """Raw pull (user 12/03), filtered in the ETL; sexual / abuse history never pulled (client: basics; minimum necessary)."""
    for folder in ("3_ehr_extract", "3_ehr_extract_all_patients"):
        sql = _no_comments(st.PACK / folder / "EHR_S06_social_history.sql")
        soc = _terms(sql, "soc")
        assert len(soc) == 75 and {"'SMOK STATUS'", "'CAFF_AMT'", "'EXERCISE'", "'CAGE SA#4'"} <= soc, folder
        assert not {"'SEXUAL ACTIV'", "'STD'", "'SEXABUSEHX'", "'HXABUSECOM'", "'HIV RISK HET'"} & soc, folder