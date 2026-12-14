"""EHR_S12 embedded images (one row per ML.DOCIMAGES image, metadata only) - agent 2.7.0, ONA IT #7 (12/08). The rules must be
S11's, word for word; only the source table and the image columns differ. Text checks only, no patient data.
   python -m pytest ehr_bridge/tests/test_s12_embedded_images.py -q"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import clinical_extract as ce
import segment_test as st
from test_s11_attached_files import S11_COLUMNS, cte, select_aliases, text

S11, S12 = "EHR_S11_attached_files.sql", "EHR_S12_embedded_images.sql"
FOLDERS = (ce.SEGMENT_DIR, ce.ALL_DIR)


def _rules(sql: str) -> str:
    """From the WITH clause up to the column list: every CTE (user list, patients, type mapping)."""
    return " ".join(sql[sql.index("WITH ona AS"):sql.index("SELECT /*csv*/")].split())


def _flags(sql: str) -> str:
    """The athena columns and the practice_owned / include_flag / exclude_reason expressions (comments dropped), up to the
    addendum parent column; the id / file columns in between are the only part allowed to differ."""
    body = re.sub(r"--[^\n]*", "", sql.split("SELECT /*csv*/", 1)[1])
    body = " ".join(body.split()).split(" AS src_parent_document_id")[0]
    return re.sub(r"pat\.ehr_mrn AS src_ehr_mrn.*?m\.doc_type AS src_doc_type", "<ids>", body)


@pytest.mark.parametrize("folder", FOLDERS, ids=["by_person", "all_patients"])
def test_s12_rules_identical_to_s11(folder):
    assert _rules(text(folder / S12)) == _rules(text(folder / S11))
    assert cte(text(folder / S12), "dmap") == cte(text(folder / S11), "dmap")


def test_s12_flags_and_athena_columns_identical_to_s11():
    assert _flags(text(ce.SEGMENT_DIR / S12)) == _flags(text(ce.SEGMENT_DIR / S11))


def test_s12_columns_are_s11_plus_the_image_columns():
    assert select_aliases(text(ce.SEGMENT_DIR / S12)) == S11_COLUMNS + ["src_image_id", "src_image_bytes", "src_image_title"]


def test_s12_one_row_per_image_and_no_bytes_selected():
    sql = text(ce.SEGMENT_DIR / S12)
    assert "FROM ML.DOCIMAGES x\nJOIN ML.DOCUMENT d ON d.SDID = x.SDID" in sql
    assert "x.PIC_ID AS src_extref_id" in sql and "'DOCIMAGES:' || x.PIC_ID AS src_file_ref" in sql
    assert not re.search(r"x\.IMAGE\b(?!_SZ)|THUMBNAIL|MONIKER", sql.split("*/", 1)[1])
    assert "OUTPUT IS PHI" in sql and "&" not in sql


def test_s12_single_patient_bind_placeholder_and_11g_rules():
    stmts = st.statements(text(ce.SEGMENT_DIR / S12))
    assert len(stmts) == 1 and st.binds(stmts[0]) == {"pm_patient_id"}
    assert stmts[0].count(ce.ONA_PLACEHOLDER) == 1
    assert not re.search(r"\bFETCH\s+FIRST\b|\bLATERAL\b|\bAPPLY\b", stmts[0], re.IGNORECASE)


def test_s12_user_list_is_bound_like_s11():
    jobs = {j["key"]: j for j in ce.query_jobs(ce.segment_files(ce.SEGMENT_DIR, ["S12"]), ["1"])}
    job = jobs["EHR_S12_embedded_images"]
    assert ce.ONA_PLACEHOLDER not in job["sql"] and job["lists"] == {"ona_pvids": ["1"]}
