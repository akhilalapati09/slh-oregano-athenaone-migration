"""Unit tests of the pure parts of oregon_sync/tools/make_synthetic_source.py (no database): the dataset, the Phase 2
mutation, the owner pairs, the DDL / statement rendering, the change statements and the guards that keep the generator
away from any database that is not a throwaway test database.   py -m pytest oregon_sync/tools -q"""
from __future__ import annotations

import csv
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ehr_bridge import clinical_extract
from oregon_sync.agent.sources import attachments, pm
from oregon_sync.tools import make_synthetic_source as gen

ROOT = Path(__file__).resolve().parents[3]
EHR_QUERIES = sorted((ROOT / "sql" / "oregon_migration_queries" / "3_ehr_extract").glob("EHR_S0*.sql"))
CHANGED_PATIENTS = ROOT / "oregon_sync" / "agent" / "sql" / "ehr" / "changed_patients.sql"
DICTIONARY = ROOT / "etl" / "meta" / "emr_dictionary" / "columns.csv"


@pytest.fixture(scope="module")
def ds() -> gen.Dataset:
    return gen.build_dataset(1)


def profiles(ds: gen.Dataset) -> dict[int, dict]:
    return {r["PatientProfileId"]: r for r in ds.pm["PatientProfile"]}


def all_values(ds: gen.Dataset):
    for tables in (ds.pm, ds.ehr):
        for rows in tables.values():
            for row in rows:
                yield from row.values()


# ---- the dataset ------------------------------------------------------------------------------------------------------------

def test_build_dataset_is_deterministic_and_seeded():
    assert gen.build_dataset(1) == gen.build_dataset(1)
    one, two = gen.build_dataset(1), gen.build_dataset(2)
    assert set(profiles(one)).isdisjoint(profiles(two))


def test_dataset_has_the_patient_shapes_the_e2e_test_needs(ds):
    people = profiles(ds)
    roles = ds.roles
    assert len(people) == 12
    assert people[roles["obsolete"]]["pstatus"] == "O"
    assert people[roles["no_patient_id"]]["PatientId"] is None
    first, second = roles["shared_guarantor_a"], roles["shared_guarantor_b"]
    assert people[first]["GuarantorId"] == people[second]["GuarantorId"] is not None
    today = [a for a in ds.pm["Appointments"] if a["ApptStart"].date() == ds.today]
    assert [a["OwnerId"] for a in today] == [roles["appointment_today"]]
    visits = [v for v in ds.pm["PatientVisit"] if v["PatientProfileId"] == roles["past_visit"]]
    assert len(visits) == 1 and visits[0]["Visit"].date() < ds.today
    visit_id = visits[0]["PatientVisitId"]
    assert any(d["PatientVisitId"] == visit_id for d in ds.pm["PatientVisitDiags"])
    assert any(p["PatientVisitId"] == visit_id for p in ds.pm["PatientVisitProcs"])
    assert all(r["Last"].startswith("TESTPATIENT") and r["Birthdate"] == datetime(1970, 1, 15) for r in people.values())


def test_dataset_carries_the_values_that_stress_the_pipeline(ds):
    middles = [r["Middle"] for r in ds.pm["PatientProfile"]]
    assert "" in middles and None in middles
    texts = [v for v in all_values(ds) if isinstance(v, str)]
    assert any(t.startswith("\\") for t in texts)
    assert any("," in t for t in texts) and any('"' in t for t in texts) and any("\r\n" in t for t in texts)
    assert any(r["First"] == "Zoë" for r in ds.pm["PatientProfile"])
    assert any(len(t) > 2000 for t in texts)
    assert not any("\x00" in t for t in texts)


def test_every_pm_row_has_exactly_the_columns_of_its_table(ds):
    assert set(ds.pm) == set(pm.PM_TABLES + pm.PM_REFERENCE)
    for table, rows in ds.pm.items():
        names = [c for c, _ in gen.PM_COLUMNS[table]]
        assert names[0] == pm.PRIMARY_KEY.get(table, pm.REFERENCE_KEY.get(table))
        assert all(list(r) == names for r in rows), table


def test_ehr_rows_cover_every_segment_shape(ds):
    linked = {r["PatientId"] for r in ds.pm["PatientProfile"] if r["PatientId"]}
    extids = {r["EXTERNALID"] for r in ds.ehr["EXTID"] if r["EXTERNALSPACE"] == gen.PM_SPACE}
    assert extids <= linked and len(extids) >= 8
    problems = ds.ehr["PROBLEM"]
    assert {p["QUALIFIER"] for p in problems} >= {None, "FH OF", "S/P"}
    assert all(p["XID"] == gen.CURRENT_XID for p in problems)
    for table in ("MEDICATE", "ALLERGY", "IMMUNIZATION", "FAMILYHEALTHHISTORY", "DOCUMENT"):
        assert ds.ehr[table], table
    heads = {h["HDID"]: h["NAME"] for h in ds.ehr["OBSHEAD"]}
    assert {heads[o["HDID"]] for o in ds.ehr["OBS"]} >= {"WEIGHT", "BP SYSTOLIC", "BP DIASTOLIC", "SMOK STATUS"}


def test_ehr_schema_covers_every_table_the_signed_off_queries_read():
    text = "\n".join(p.read_text(encoding="utf-8") for p in [*EHR_QUERIES, CHANGED_PATIENTS])
    assert len(EHR_QUERIES) == 10
    assert set(re.findall(r"\bML\.([A-Z_]+)\b", text)) <= set(gen.EHR_COLUMNS)


def test_ehr_column_types_come_from_the_dictionary():
    with DICTIONARY.open(encoding="utf-8") as fh:
        dictionary = {(r["table"], r["column"]): r["type"] for r in csv.DictReader(fh)}
    for table, columns in gen.EHR_COLUMNS.items():
        for name, sql_type, _ in columns:
            assert dictionary.get((table, name)) == sql_type, f"{table}.{name}"


def test_every_ehr_row_has_the_columns_of_its_table(ds):
    assert set(ds.ehr) == set(gen.EHR_COLUMNS)
    for table, rows in ds.ehr.items():
        names = [c for c, _, _ in gen.EHR_COLUMNS[table]]
        mandatory = [c for c, _, m in gen.EHR_COLUMNS[table] if m]
        assert all(list(r) == names for r in rows), table
        assert all(r[c] is not None for r in rows for c in mandatory), table


# ---- EHR outputs: the signed-off queries' headers ---------------------------------------------------------------------------

def _top_select(text: str) -> int:
    """Index just after the last SELECT at parenthesis depth 0 (the statement's final select list)."""
    depth, quote, last = 0, None, -1
    for i, ch in enumerate(text):
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "()":
            depth += 1 if ch == "(" else -1
        elif depth == 0 and text[i:i + 6].upper() == "SELECT" and (i == 0 or not text[i - 1].isalnum()):
            last = i
    return last + 6


def select_header(statement: str) -> list[str]:
    """The output header of one statement as the runner writes it: quoted aliases kept, unquoted names through
    clinical_extract.column_name (Oracle upper-cases them; names with '_' come back lower case)."""
    text = re.sub(r"--[^\n]*", "", statement)
    items, depth, quote, current, i = [], 0, None, "", _top_select(text)
    while i < len(text):
        ch = text[i]
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "()":
            depth += 1 if ch == "(" else -1
        elif depth == 0 and ch == ",":
            items.append(current)
            current, i = "", i + 1
            continue
        elif depth == 0 and re.match(r"FROM\b", text[i:], re.IGNORECASE) and not text[i - 1].isalnum():
            items.append(current)
            break
        current += ch
        i += 1
    header = []
    for item in (s.strip() for s in items):
        quoted = re.search(r'AS\s+"([^"]+)"$', item)
        header.append(quoted[1] if quoted else clinical_extract.column_name(re.search(r"(\w+)$", item)[1].upper()))
    return header


def signed_off_headers() -> dict[str, list[str]]:
    out = {}
    for path in EHR_QUERIES:
        statements = clinical_extract.st.statements(path.read_text(encoding="utf-8"))
        for n, statement in enumerate(statements):
            out[path.stem + ("" if len(statements) == 1 else "_" + "ABCDEFGH"[n])] = select_header(statement)
    return out


def test_generator_ehr_headers_equal_the_signed_off_queries():
    headers = signed_off_headers()
    assert len(headers) == 12 and headers["EHR_S05_vitals_B"][0] == "HDID"
    assert {k: list(v) for k, v in gen.EHR_OUTPUT_COLUMNS.items()} == headers
    assert all("Extraction Date" in headers[k] for k in ("EHR_S01_problems", "EHR_S02_medications", "EHR_S03_allergies",
                                                         "EHR_S04_immunizations"))


def test_ehr_outputs_cover_every_query_with_its_header_and_the_extraction_day(ds):
    linked = [r["PatientId"] for r in ds.pm["PatientProfile"] if r["PatientId"]]
    outputs = gen.ehr_outputs(ds, linked, datetime(2026, 11, 23, 12, 0))
    assert set(outputs) == set(gen.EHR_OUTPUT_COLUMNS)
    for key, (header, rows) in outputs.items():
        assert header == gen.EHR_OUTPUT_COLUMNS[key] and rows, key
        assert all(len(row) == len(header) and all(isinstance(v, str) for v in row) for row in rows), key
    s01 = outputs["EHR_S01_problems"]
    assert {row[s01[0].index("Extraction Date")] for row in s01[1]} == {"11/23/2026"} and len(s01[1]) == 3
    later = gen.ehr_outputs(gen.mutate(ds), linked, datetime(2026, 11, 24, 12, 0))["EHR_S01_problems"]
    assert {row[later[0].index("Extraction Date")] for row in later[1]} == {"11/24/2026"}


def test_ehr_outputs_only_for_the_asked_charts(ds):
    one = next(r["PatientId"] for r in ds.pm["PatientProfile"] if r["PatientProfileId"] == ds.roles["past_visit"])
    outputs = gen.ehr_outputs(ds, [one], datetime(2026, 11, 23))
    patient_rows = [row for key, (header, rows) in outputs.items() if "Client Record Number 1" in header for row in rows]
    assert patient_rows and {row[1] for row in patient_rows} == {one}


# ---- attachments ------------------------------------------------------------------------------------------------------------

def test_attachments_drop_gives_three_rejects_with_the_expected_reasons(ds, tmp_path):
    manifest = gen.write_attachments(tmp_path, ds)
    result = attachments.read_manifest(manifest, tmp_path)
    assert sorted(r.reason for r in result.rejects) == ["DUPLICATE_DOCUMENT_ID", "FILE_MISSING", "ID_SCIENTIFIC_NOTATION"]
    assert len(result.rows) == len(ds.documents) - 3
    owner = profiles(ds)[ds.roles["past_visit"]]["PatientId"]
    assert {d.row["PM_PATIENT_ID"] for d in ds.documents} == {owner} | {d.pm_patient_id for d in result.rows}


def test_manifest_has_the_fifteen_template_columns(ds):
    header = next(csv.reader(gen.manifest_text(ds).splitlines()))
    assert tuple(header) == attachments.COLUMNS


# ---- Phase 2 mutation -------------------------------------------------------------------------------------------------------

def test_mutate_applies_exactly_the_phase2_changes(ds):
    after = gen.mutate(ds)
    assert after is not ds and gen.build_dataset(1) == ds          # the input is left as it was
    assert (ds.extraction_date, after.extraction_date) == (ds.today, ds.today + timedelta(days=1))
    changes = gen.changes(gen.PM_KEYS, ds.pm, after.pm)
    summary = sorted((c.table, c.op) for c in changes)
    assert summary == [("Appointments", "delete"), ("Appointments", "update"), ("PatientProfile", "insert")]
    moved = next(c for c in changes if c.op == "update")
    assert moved.key == (after.roles["rescheduled_appointment"],)
    old = next(a for a in ds.pm["Appointments"] if a["AppointmentsId"] == moved.key[0])
    assert moved.row["ApptStart"] != old["ApptStart"] and moved.row["OwnerId"] == old["OwnerId"]
    gone = next(c for c in changes if c.op == "delete")
    assert gone.key == (after.roles["deleted_appointment"],)
    new = next(c for c in changes if c.op == "insert")
    assert new.row["PatientProfileId"] == after.roles["new_patient"] and new.row["PatientId"]


def test_mutate_edits_one_problem_as_a_new_current_version(ds):
    after = gen.mutate(ds)
    changes = sorted((c.table, c.op) for c in gen.changes(gen.EHR_KEYS, ds.ehr, after.ehr))
    assert changes == [("PROBLEM", "insert"), ("PROBLEM", "update")]
    sprid = after.roles["edited_problem"]
    versions = [p for p in after.ehr["PROBLEM"] if p["SPRID"] == sprid]
    current = [p for p in versions if p["XID"] == gen.CURRENT_XID]
    assert len(versions) == 2 and len(current) == 1
    assert current[0]["DB_CREATE_DATE"] is gen.SERVER_NOW
    before = next(p for p in ds.ehr["PROBLEM"] if p["SPRID"] == sprid)
    assert current[0]["DESCRIPTION"] != before["DESCRIPTION"]


def test_ehr_changed_patients_names_the_charts_whose_rows_changed(ds):
    after = gen.mutate(ds)
    owner = next(p for p in after.ehr["PROBLEM"] if p["SPRID"] == after.roles["edited_problem"])["PID"]
    expected = {e["EXTERNALID"] for e in after.ehr["EXTID"] if e["INTERNALID"] == owner}
    assert gen.ehr_changed_patients(ds, after) == expected and len(expected) == 1


# ---- owners -----------------------------------------------------------------------------------------------------------------

def test_owner_pairs_follow_the_agent_patient_key(ds):
    roles = ds.roles
    guarantor = profiles(ds)[roles["shared_guarantor_a"]]["GuarantorId"]
    pairs = gen.owner_pairs(ds.pm, "Guarantor")
    assert sorted(o for k, o in pairs if k == guarantor) == sorted([roles["shared_guarantor_a"], roles["shared_guarantor_b"]])
    visit = next(v for v in ds.pm["PatientVisit"] if v["PatientProfileId"] == roles["past_visit"])
    diag_owners = {o for k, o in gen.owner_pairs(ds.pm, "PatientVisitDiags")
                   if k in {d["PatientVisitDiagsId"] for d in ds.pm["PatientVisitDiags"]
                            if d["PatientVisitId"] == visit["PatientVisitId"]}}
    assert diag_owners == {roles["past_visit"]}
    assert all(isinstance(k, int) for k, _ in gen.owner_pairs(ds.pm, "PatientContacts"))
    assert gen.owner_pairs(ds.pm, "PatientProfile") == sorted((p, p) for p in profiles(ds))


# ---- rendering ----------------------------------------------------------------------------------------------------------------

def test_mssql_ddl_and_insert_are_parameterised():
    create = gen.mssql_create("PatientProfile")
    assert create.startswith("CREATE TABLE [dbo].[PatientProfile] (") and "PRIMARY KEY ([PatientProfileId])" in create
    insert = gen.mssql_insert("Employer", ("EmployerId", "Name"))
    assert insert == "INSERT INTO [dbo].[Employer] ([EmployerId], [Name]) VALUES (%s, %s)"


def test_oracle_insert_renders_server_now_as_sysdate_not_a_bind():
    sql, binds = gen.oracle_insert("PROBLEM", {"PRID": 1, "DB_CREATE_DATE": gen.SERVER_NOW, "DESCRIPTION": "x"})
    assert sql == "INSERT INTO ML.PROBLEM (PRID, DB_CREATE_DATE, DESCRIPTION) VALUES (:1, SYSDATE, :2)"
    assert binds == [1, "x"]
    assert gen.oracle_create("EXTID").startswith("CREATE TABLE ML.EXTID (INTERNALID NUMBER(38,0) NOT NULL")


def test_change_statements_carry_values_only_as_binds(ds):
    after = gen.mutate(ds)
    for change in gen.changes(gen.PM_KEYS, ds.pm, after.pm):
        sql, binds = gen.mssql_change(change)
        assert "TESTPATIENT" not in sql and binds
        assert sql.count("%s") == len(binds)
    statements = [gen.oracle_change(c) for c in gen.changes(gen.EHR_KEYS, ds.ehr, after.ehr)]
    update = next(s for s, _ in statements if s.startswith("UPDATE"))
    assert "DB_UPDATED_DATE = SYSDATE" in update and update.endswith("WHERE PRID = :2")


# ---- guards -------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["oregon_sync_test", "oregon_sync_test_1a2b", "OREGON_SYNC_TEST_X"])
def test_mssql_guard_accepts_throwaway_databases(name):
    gen.mssql_guard(name)


@pytest.mark.parametrize("name", ["Neurology", "athenapm_oregano", "oregano_stage", "master", "", "x_oregon_sync_test", None])
def test_mssql_guard_refuses_any_other_database(name):
    with pytest.raises(gen.GuardError, match="NOT_A_TEST_DATABASE"):
        gen.mssql_guard(name)


def test_oracle_guard_accepts_the_ml_schema_of_an_express_edition_with_only_our_tables():
    gen.oracle_guard("ML", "XE", [])
    gen.oracle_guard("ml", "xe", ["PERSON", "EXTID"])


@pytest.mark.parametrize("user, db, tables, code", [
    ("ONASMARTLINKS", "XE", [], "NOT_THE_TEST_SCHEMA"),
    ("SYSTEM", "XE", [], "NOT_THE_TEST_SCHEMA"),
    ("ML", "CPOEMR", [], "NOT_A_TEST_DATABASE"),
    ("ML", None, [], "NOT_A_TEST_DATABASE"),
    ("ML", "XE", ["PERSON", "AADCONFIGURATION"], "SCHEMA_NOT_EMPTY"),
])
def test_oracle_guard_refuses_anything_else(user, db, tables, code):
    with pytest.raises(gen.GuardError, match=code):
        gen.oracle_guard(user, db, tables)


class RecordingCursor:
    def __init__(self, answers):
        self.answers, self.executed, self._rows = list(answers), [], []

    def execute(self, sql, params=None):
        self.executed.append(sql)
        self._rows = self.answers.pop(0) if self.answers else []

    def executemany(self, sql, rows):
        self.executed.append(sql)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class RecordingConnection:
    def __init__(self, answers):
        self.cur = RecordingCursor(answers)

    def cursor(self):
        return self.cur

    def commit(self):
        self.cur.executed.append("COMMIT")


def test_apply_pm_refuses_a_real_database_before_any_write(ds):
    conn = RecordingConnection([[("Neurology",)]])
    with pytest.raises(gen.GuardError, match="NOT_A_TEST_DATABASE"):
        gen.apply_pm(conn, ds)
    assert conn.cur.executed == [gen.MSSQL_DB_NAME_SQL]


def test_apply_ehr_refuses_a_real_database_before_any_write(ds):
    conn = RecordingConnection([[("ML", "CPOEMR")], []])
    with pytest.raises(gen.GuardError, match="NOT_A_TEST_DATABASE"):
        gen.apply_ehr(conn, ds)
    assert conn.cur.executed == [gen.ORACLE_WHO_SQL, gen.ORACLE_TABLES_SQL]


def test_apply_pm_creates_every_table_then_inserts_on_a_test_database(ds):
    conn = RecordingConnection([[("oregon_sync_test_x",)]])
    gen.apply_pm(conn, ds)
    creates = [s for s in conn.cur.executed if s.startswith("CREATE TABLE")]
    assert len(creates) == len(gen.PM_COLUMNS)
    assert all(s.startswith(("CREATE TABLE", "INSERT INTO", gen.MSSQL_DB_NAME_SQL)) for s in conn.cur.executed)
