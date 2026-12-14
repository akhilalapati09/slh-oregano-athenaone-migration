"""Document type -> athena category (the dmap CTE of S09 / S11) per the client's answers in our mapping workbook
(Oregon_document_type_mapping_for_confirmation_20261129, read 2026-12-04). Text checks only - no patient data.
   python -m pytest ehr_bridge/tests/test_document_type_mapping.py -q"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import clinical_extract as ce

FILES = [folder / name for folder in (ce.SEGMENT_DIR, ce.ALL_DIR)
         for name in ("EHR_S09_documents_index.sql", "EHR_S11_attached_files.sql")]
IDS = [f"{p.parent.name}/{p.name[:7]}" for p in FILES]


def flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").replace("' || CHR(38) || '", "&").split())


def dmap(path: Path) -> dict[str, str]:
    """{EHR document type: category} from the WHEN dt.DESCRIPTION IN (...) THEN '...' branches."""
    body = flat(path).split("dmap AS (", 1)[1].split("FROM ML.DOCTYPES dt)", 1)[0]
    out: dict[str, str] = {}
    for names, cat in re.findall(r"WHEN dt\.DESCRIPTION IN \((.*?)\) THEN '([^']+)'", body):
        for name in re.findall(r"'([^']+)'", names):
            assert name not in out, f"{name} mapped twice"
            out[name] = cat
    return out


CLIENT_1129 = {
    # not migrated (client: 'Do not need to move into athenaOne')
    "Preload": "SKIP", "ezAccess": "SKIP", "WCE": "SKIP", "CHADIS": "SKIP", "Photographs": "SKIP",
    # client said N, use instead
    "Handout": "Clinical Document", "Research Visit": "Clinical Document", "Internal Correspondence": "Clinical Document",
    "External Correspondence": "Clinical Document", "Rx Refill": "Clinical Document", "Medical Letters": "Clinical Document",
    "Internal Other": "Admin", "Prior Authorization": "Admin", "Clinic Consult": "Encounter Document - Progress Note",
    "Omnibus": "Admin - Consent",
    # agreed as proposed (spot checks)
    "Office Visit": "Encounter Document - Progress Note", "Lab Report": "Lab Result", "Phone Note": "Phone Message",
    "Imaging Report": "Imaging/Diagnostic Result", "Letter": "Admin - Signed Forms & Letters",
    "Consult": "Clinical Document - Consult Note", "Append": "APPEND", "Filed in Error": "DROP",
    # client asked for examples - kept as proposed until they answer
    "External Other": "Clinical Document", "Pharmacy Responses": "Phone Message", "Ancillary Report":
        "Imaging/Diagnostic Result", "PFT": "Imaging/Diagnostic Result"}


@pytest.mark.parametrize("path", FILES, ids=IDS)
@pytest.mark.parametrize("doc_type,category", CLIENT_1129.items())
def test_client_answers_are_in_the_mapping(path, doc_type, category):
    assert dmap(path).get(doc_type) == category


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_no_type_waits_for_a_client_decision_any_more(path):
    sql = flat(path)
    assert "ASK" not in set(dmap(path).values()) and "'ASK'" not in sql and "waiting for client decision" not in sql


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_unnamed_types_are_not_migrated(path):
    """'type 32' / 'type 0' have no name in athenaFlow: client said leave out. No DOCTYPES row -> m.category is NULL."""
    sql = flat(path)
    assert "WHEN dt.DESCRIPTION IS NULL THEN 'SKIP'" in sql
    assert "WHEN NVL(m.category, 'SKIP') IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN 'N'" in sql
    assert ("WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'client decision: document type not migrated (mapping sheet "
            "11/29)'") in sql


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_skip_has_no_athena_category(path):
    # S11 puts the addendum rule (parent's category) first: "CASE WHEN m.category = 'APPEND' THEN ... WHEN ..."
    assert ("WHEN m.category NOT IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN m.category END AS "
            "\"Document Category\"") in flat(path)


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_office_visit_note_carries_the_visit_date(path):
    """Client: Office Visit - visit type (the summary) and date of visit in the Internal Note, to make it searchable."""
    assert ("SUBSTR(NVL(m.doc_type, 'type ' || d.DOCTYPE) || CASE WHEN m.doc_type = 'Office Visit' THEN ' ' || "
            "TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'MM/DD/YYYY') END || CASE WHEN d.SUMMARY IS NOT "
            "NULL THEN ' - ' || d.SUMMARY END, 1, 4000)") in flat(path)    # S11: the ELSE of the addendum note
