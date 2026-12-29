"""P1: PM-attached files sizing (mapping sheet #8) as PM report queries in the signed pack (source pm, agent 2.4.0+).
Text checks only - no database.   python -m pytest ehr_bridge/tests/test_p1_pm_reports.py -q"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import segment_test as st
from oregon_sync.common import query_pack as qp
from oregon_sync.tools import query_pack_tool as qpt

P1 = ("P1A", "P1B", "P1C")


def found() -> dict:
    return {c.id: c for c in qpt.collect(st.PACK)}


def test_p1_is_three_pm_reports_in_the_pack():
    reports = found()
    assert {i: reports[i].source for i in P1} == dict.fromkeys(P1, "pm")
    assert all(c.source == "ehr" for i, c in reports.items() if not i.startswith(("P", "M")))   # M = PM patient level


@pytest.mark.parametrize("rid", P1)
def test_p1_reads_names_and_counts_only(rid):
    sql = found()[rid].sql
    qp.check_read_only(sql)
    cols = re.findall(r"\bAS ([a-z_]+)\b", sql)
    assert cols and not qp.identifying_columns(cols) and "PatientProfileAttachment" in sql
    assert not re.search(r"\b(xform|ref|src|out|etl)\.\w+", sql, re.I) and "%" not in sql


def test_p1c_counts_rows_without_reading_columns():
    assert found()["P1C"].sql.split("FROM")[0].strip() == "SELECT COUNT_BIG(*) AS attachment_rows"


P2 = ("P2A", "P2B", "P2C")


@pytest.mark.parametrize("rid", P2)
def test_p2_is_a_counts_only_pm_report(rid):
    query = found()[rid]
    qp.check_read_only(query.sql)
    cols = re.findall(r"\bAS ([a-z_0-9]+)\b", query.sql.split("FROM dbo.PatientProfileAttachment")[0].split(")\nSELECT")[-1])
    assert query.source == "pm" and cols and not qp.identifying_columns(cols)
    assert "GROUP BY" in query.sql and "DATALENGTH(a.Data)" in query.sql


def test_p2_never_outputs_a_file_name():
    for rid in P2:
        sql = found()[rid].sql
        uses = [m.start() for m in re.finditer(r"\bName\b", sql)]
        assert all(re.search(r"(REVERSE|RIGHT)\(a\.$", sql[:i]) for i in uses), rid   # only to derive the extension
