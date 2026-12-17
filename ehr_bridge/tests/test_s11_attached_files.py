"""EHR_S11 attached files (one row per ML.EXTREFERENCES file) and the client user list bound into the ona CTE of S09 / S11.
Text checks and a fake database only - synthetic ids, no patient data.
   python -m pytest ehr_bridge/tests/test_s11_attached_files.py -q"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import clinical_extract as ce
import segment_test as st

REPO = Path(__file__).resolve().parents[2]
S09, S11 = "EHR_S09_documents_index.sql", "EHR_S11_attached_files.sql"
FOLDERS = (ce.SEGMENT_DIR, ce.ALL_DIR)
S11_COLUMNS = [
    "Record Number Category 1", "Client Record Number 1", "Last Name", "First Name", "Middle Name", "DOB", "Legal Sex",
    "Department", "Document Date/Time", "Document Category", "Document Label", "Internal Notes/Description", "Notes",
    "src_ehr_mrn", "src_document_id", "src_extref_id", "src_master_document_id", "src_reference_type", "src_file_ref",
    "src_file_extension", "src_doc_type", "src_status", "practice_owned", "include_flag", "exclude_reason",
    "src_owner_pvid", "src_signer_pvid", "src_confidentiality", "src_parent_document_id",
    "src_attachment_title"]
USER_FILE = REPO / "etl" / "ref" / "oregano" / "ona_user_pvids.csv"


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def cte(sql: str, name: str) -> str:
    """The body of one WITH element, whitespace-normalised (from 'name AS (' to the next top-level CTE / SELECT)."""
    body = re.search(rf"\b{name} AS \((.*?)\)\s*(?:,\s*\w+ AS \(|SELECT /\*csv\*/)", sql, re.DOTALL)
    assert body, name
    return " ".join(body.group(1).split())


def select_aliases(sql: str) -> list[str]:
    select = sql.split("SELECT /*csv*/", 1)[1].split("\nFROM ML.", 1)[0]
    select = re.sub(r"--[^\n]*", "", select)
    return [q or u for q, u in re.findall(r'\bAS "([^"]+)"|\bAS ([a-z_]+)\b(?=\s*(?:,|$))', select)]


# ---------- segment selection ----------

def test_segment_files_includes_s11_excludes_s10(tmp_path):
    for seg in ("S00_scope", "S09_documents", "S10_text", "S11_files"):
        (tmp_path / f"EHR_{seg}.sql").write_text("SELECT 1 FROM DUAL;", encoding="utf-8")
    assert [f.name for f in ce.segment_files(tmp_path, [])] == ["EHR_S00_scope.sql", "EHR_S09_documents.sql",
                                                                 "EHR_S11_files.sql"]
    assert [f.name for f in ce.segment_files(tmp_path, ["S11"])] == ["EHR_S11_files.sql"]
    assert ce.segment_files(tmp_path, ["S10"]) == []


def test_every_segment_file_has_a_generated_all_patient_version_including_s11():
    assert (ce.ALL_DIR / S11).is_file()
    assert not (ce.ALL_DIR / "EHR_S10_document_text_and_audit_trail.sql").exists()


# ---------- S11 text rules ----------

def test_s11_dmap_identical_to_s09():
    for folder in FOLDERS:
        assert cte(text(folder / S11), "dmap") == cte(text(folder / S09), "dmap"), folder.name


@pytest.mark.parametrize("name", ["ona", "onaset", "link", "pat"])
def test_s11_shares_the_s09_scope_ctes(name):
    assert cte(text(ce.SEGMENT_DIR / S11), name) == cte(text(ce.SEGMENT_DIR / S09), name)


def test_s11_ona_placeholder():
    for folder in FOLDERS:
        assert "SELECT PVID FROM ML.USR WHERE PVID IN (NULL))" in text(folder / S11)


def test_s11_columns_in_order():
    assert select_aliases(text(ce.SEGMENT_DIR / S11)) == S11_COLUMNS


def test_s11_flags_are_s09_flags_after_the_addendum_rule():
    """Every non-addendum file is flagged exactly as S09; a signed addendum file follows its parent (user 12/04, sheet #11:
    a file cannot be merged into the parent note without conversion, so it moves as its own document)."""
    s09, s11 = (" ".join(text(ce.SEGMENT_DIR / f).split()) for f in (S09, S11))
    for alias in ("practice_owned", "include_flag", "exclude_reason"):
        expr = re.search(rf"(CASE WHEN [^;]*? END) AS {alias}", s09).group(1).rsplit("CASE WHEN", 1)
        assert f"ELSE CASE WHEN{expr[1]} END AS {alias}" in s11, alias
        assert re.search(rf"CASE WHEN m\.category = 'APPEND'[^;]*? ELSE CASE WHEN{re.escape(expr[1])} END AS {alias}", s11), alias


def test_s11_addendum_file_follows_its_parent_document():
    sql = " ".join(text(ce.SEGMENT_DIR / S11).split())
    assert "LEFT JOIN ML.DOCUMENT pd ON pd.SDID = d.XID AND pd.PID = d.PID AND m.category = 'APPEND'" in sql
    assert "LEFT JOIN dmap pmap ON pmap.DTID = pd.DOCTYPE" in sql
    for reason in ("addendum - parent document not found", "addendum - parent document not signed",
                   "addendum - parent document type not migrated"):
        assert reason in sql
    assert "'Addendum to ' || NVL(pmap.doc_type, 'type ' || pd.DOCTYPE)" in sql
    assert "WHEN m.category = 'APPEND' THEN CASE WHEN pmap.category NOT IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') "            "THEN pmap.category END" in sql


def test_s11_one_row_per_file_and_file_columns():
    sql = text(ce.SEGMENT_DIR / S11)
    assert "FROM ML.EXTREFERENCES x\nJOIN ML.DOCUMENT d ON d.SDID = x.DOCID" in sql
    assert "TRIM(x.MONIKER) AS src_file_ref" in sql and "x.EXTREFID AS src_extref_id" in sql
    assert "SUBSTR(TRIM(x.DESCRIPTION), 1, 500) AS src_attachment_title" in sql
    assert "OUTPUT IS PHI" in sql and "&" not in sql


def test_s11_single_patient_bind_and_11g_rules():
    stmts = st.statements(text(ce.SEGMENT_DIR / S11))
    assert len(stmts) == 1 and st.binds(stmts[0]) == {"pm_patient_id"}
    assert not re.search(r"\bFETCH\s+FIRST\b|\bLATERAL\b|\bAPPLY\b", stmts[0], re.IGNORECASE)


# ---------- the client user list (ona CTE) ----------

def test_read_user_pvids_dedupes_in_order(tmp_path):
    path = tmp_path / "u.csv"
    path.write_text("PVID\n1000000000000002\n1000000000000001\n1000000000000002\n\n", encoding="utf-8")
    assert ce.read_user_pvids(path) == ["1000000000000002", "1000000000000001"]


@pytest.mark.parametrize("content", ["PVID\n12a\n", "PVID\n1e15\n", "staff\n1\n", "PVID\n", "PVID,staff_name\n1,X\n"])
def test_read_user_pvids_refuses_anything_but_a_pvid_only_list(tmp_path, content):
    path = tmp_path / "u.csv"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ce.ExtractError) as err:
        ce.read_user_pvids(path)
    assert "12a" not in str(err.value) and "X" not in str(err.value).replace("PVID", "")


def test_reference_user_list_holds_pvids_only():
    with USER_FILE.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ["PVID"] and all(len(r) == 1 and r[0].isdigit() for r in rows[1:])
    assert len(ce.read_user_pvids(USER_FILE)) == len(rows) - 1 == 400


def test_user_list_replaces_the_placeholder_with_a_bound_collection():
    jobs = {j["key"]: j for j in ce.query_jobs(ce.segment_files(ce.SEGMENT_DIR, ["S01", "S09", "S11"]), ["1", "2"])}
    for key in ("EHR_S09_documents_index", "EHR_S11_attached_files"):
        sql = jobs[key]["sql"]
        assert ce.ONA_PLACEHOLDER not in sql and ce.ONA_BOUND in sql and "TABLE(:ona_pvids)" in sql
        assert jobs[key]["lists"] == {"ona_pvids": ["1", "2"]} and not jobs[key]["placeholder_allowlist"]
    assert jobs["EHR_S01_problems"]["lists"] == {}


def test_without_a_user_list_the_placeholder_stays_and_is_flagged():
    job = next(j for j in ce.query_jobs(ce.segment_files(ce.SEGMENT_DIR, ["S11"])))
    assert ce.ONA_PLACEHOLDER in job["sql"] and job["placeholder_allowlist"] and job["lists"] == {}


class ListCursor:
    def __init__(self, seen): self.seen, self.arraysize, self.description = seen, 0, [("Client Record Number 1",)]

    def execute(self, sql, params=None):
        if not sql.startswith("SET TRANSACTION"):
            self.seen.append((sql, {k: list(v) for k, v in (params or {}).items()}))

    def fetchall(self): return [("1001",)]


class ListCon:
    def __init__(self, seen): self.seen, self.call_timeout = seen, 0
    def cursor(self): return ListCursor(self.seen)
    def gettype(self, name): return type("T", (), {"newobject": staticmethod(lambda items: tuple(items))})()
    def commit(self): pass
    def close(self): pass


def test_extract_binds_the_user_list_next_to_the_patient_batch(tmp_path):
    seen: list = []
    db = ce.Db("pw", connect=lambda *a: ListCon(seen))
    rows = ce.extract_for_ids(db, ["1001"], tmp_path, ["S11"], user_pvids=["1000000000000001"])
    assert rows == {"EHR_S11_attached_files": 1}
    sql, params = seen[0]
    assert params == {"pm_ids": ["1001"], "ona_pvids": ["1000000000000001"]} and "TABLE(:ona_pvids)" in sql


def test_cli_user_list_is_logged_as_a_count_only(tmp_path, monkeypatch):
    users = tmp_path / "users.csv"
    users.write_text("PVID\n1000000000000001\n1000000000000002\n", encoding="utf-8")
    ids = tmp_path / "ids.txt"
    ids.write_text("1001\n", encoding="utf-8")
    monkeypatch.setattr(ce.getpass, "getpass", lambda *a: "pw")
    seen: list = []
    assert ce.main(["--ids-file", str(ids), "--out", str(tmp_path / "o"), "--segments", "S09",
                    "--user-pvids", str(users)], connect=lambda *a: ListCon(seen)) == 0
    log = next((tmp_path / "o").glob("run_*/extract_log.txt")).read_text(encoding="utf-8")
    assert "user list: 2 users bound" in log and "1000000000000001" not in log and "NOTE" not in log
    assert seen[0][1]["ona_pvids"] == ["1000000000000001", "1000000000000002"]
