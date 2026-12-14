"""Queries answering the client's mapping sheet (11/29, read 12/04): Q8 undated documents, Q9 unsigned documents, Q10
titles of the 4 'need examples' types (counts-only agent reports); R1 / R2 patient-level lists the practice runs on ONA0067;
P1 (PM files) is in test_p1_pm_reports.py. Text checks only - no database, no patient data.
   python -m pytest ehr_bridge/tests/test_mapping_sheet_followups.py -q"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import segment_test as st
from oregon_sync.common import query_pack as qp
from oregon_sync.tools import query_pack_tool as qpt

PACK = st.PACK
REPORTS = {"Q8": "Q8_undated_documents.sql", "Q9": "Q9_unsigned_documents.sql", "Q10": "Q10_document_type_examples.sql"}
REVIEW = [PACK / "6_client_review" / f for f in ("R1_unsigned_documents_list.sql", "R2_document_type_examples.sql")]
EXAMPLE_TYPES = ("'External Other', 'Pharmacy Responses', 'Ancillary Report', 'PFT'")


def no_comments(text: str) -> str:
    return re.sub(r"--[^\n]*", "", re.sub(r"/\*(?!\+|csv).*?\*/", "", text, flags=re.S))


def aliases(sql: str) -> list[str]:
    final = re.split(r"SELECT /\*csv\*/", sql, maxsplit=1)[1].split("\n  FROM", 1)[0]
    return [q or u for q, u in re.findall(r'\bAS "([^"]+)"|\bAS ([a-z_0-9]+)\b', final)]


@pytest.mark.parametrize("rid", REPORTS)
def test_report_is_in_the_query_pack_and_read_only(rid):
    found = {c.id: c for c in qpt.collect(PACK)}
    assert rid in found and found[rid].origin == f"5_ehr_reports/{REPORTS[rid]}#1"
    qp.check_read_only(found[rid].sql)


@pytest.mark.parametrize("rid", REPORTS)
def test_report_is_counts_only(rid):
    sql = (PACK / "5_ehr_reports" / REPORTS[rid]).read_text(encoding="utf-8")
    cols = aliases(sql)
    assert cols and "documents" in cols and not qp.identifying_columns(cols)
    assert not re.search(r"LASTNAME|FIRSTNAME|DATEOFBIRTH|PATIENTID|EXTERNALID\b|VISDOCID", no_comments(sql))
    assert "GROUP BY" in sql and "EXTERNALSPACE = 1488220451000640" in sql


def test_q8_counts_every_kind_of_unusable_date():
    sql = " ".join((PACK / "5_ehr_reports" / REPORTS["Q8"]).read_text(encoding="utf-8").split())
    assert ("WHERE d.CLINICALDATE IS NULL OR d.CLINICALDATE <= 0 OR d.CLINICALDATE > (SYSDATE - DATE '1960-01-01') * "
            "86400000000") in sql
    for col in ("no_date", "date_01_01_1960", "before_1960", "future_date", "has_created_date"):
        assert f"AS {col}" in sql


def test_q9_is_the_unsigned_rule_of_s09():
    sql = (PACK / "5_ehr_reports" / REPORTS["Q9"]).read_text(encoding="utf-8")
    assert "WHERE NVL(d.STATUS, '-') <> 'S'" in sql and "owner_home_location" in sql


def test_q10_hides_titles_used_on_few_documents():
    sql = " ".join((PACK / "5_ehr_reports" / REPORTS["Q10"]).read_text(encoding="utf-8").split())
    assert "HAVING COUNT(*) >= 11" in sql and EXAMPLE_TYPES in sql and "d.STATUS = 'S'" in sql


@pytest.mark.parametrize("path", REVIEW, ids=lambda p: p.name)
def test_review_lists_stay_out_of_the_agent_pack(path):
    assert path.is_file()
    assert all(not c.origin.startswith("6_client_review") for c in qpt.collect(PACK))


@pytest.mark.parametrize("path", REVIEW, ids=lambda p: p.name)
def test_review_lists_are_minimum_necessary(path):
    text = path.read_text(encoding="utf-8")
    code = no_comments(text)
    assert "OUTPUT IS PATIENT DATA" in text and "&" not in text and "ONA0067" in text
    qp.check_read_only(code)
    assert len(st.statements(text)) == 1 and not st.binds(st.statements(text)[0])
    assert not re.search(r"p\.(LASTNAME|FIRSTNAME|MIDDLENAME|DATEOFBIRTH|SEX|SSN)|ADDRESS|PHONE", code)


def test_r1_lists_unsigned_documents_only():
    code = no_comments(REVIEW[0].read_text(encoding="utf-8"))
    assert "WHERE NVL(d.STATUS, '-') <> 'S'" in code and "SUMMARY" not in code


def test_r2_lists_ten_signed_examples_per_type():
    code = " ".join(no_comments(REVIEW[1].read_text(encoding="utf-8")).split())
    assert EXAMPLE_TYPES in code and "WHERE r.rn <= 10" in code and "d.STATUS = 'S'" in code


# Q11 (the ONA lead's Type mapping comments, read 12/04): does the document title (SUMMARY, our Internal Note) hold the visit
# type (Office Visit), the imaging type (Imaging Report), the medication / approved / denied (Prior Authorization)?
Q11_TYPES = "'Office Visit', 'Imaging Report', 'Prior Authorization'"


def test_q11_is_two_counts_only_reports_in_the_pack():
    found = {c.id: c for c in qpt.collect(PACK)}
    assert {"Q11A", "Q11B"} <= set(found)
    for rid in ("Q11A", "Q11B"):
        sql = found[rid].sql
        qp.check_read_only(sql)
        final = re.split(r"\nSELECT\s", sql)[-1].split("\n  FROM", 1)[0]               # the final SELECT's column list
        cols = [re.findall(r"[a-z_0-9]+", item)[-1] for item in re.split(r",(?![^(]*\))", final)]
        assert cols and "documents" in cols and not qp.identifying_columns(cols)
        assert Q11_TYPES in " ".join(sql.split()) and "d.STATUS = 'S'" in sql
        assert not re.search(r"LASTNAME|FIRSTNAME|DATEOFBIRTH|PATIENTID|VISDOCID", no_comments(sql))


def test_q11a_hides_rare_titles_and_caps_each_type():
    sql = " ".join({c.id: c for c in qpt.collect(PACK)}["Q11A"].sql.split())
    assert "HAVING COUNT(*) >= 11" in sql and "rn <= 150" in sql


def test_q11b_counts_the_words_ona_asked_for():
    sql = {c.id: c for c in qpt.collect(PACK)}["Q11B"].sql
    for col in ("no_title", "mentions_approved", "mentions_denied", "distinct_titles"):
        assert f"AS {col}" in sql
