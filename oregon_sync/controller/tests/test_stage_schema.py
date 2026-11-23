"""Unit tests for oregon_sync/controller/stage_schema.py: the staging schema rules, the table spec and the load SQL it renders.
Pure: synthetic schema rows and headers only, nothing touches SQL Server (the T-SQL is checked as text).
   py -m pytest oregon_sync/controller/tests/test_stage_schema.py -q"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from oregon_sync.agent.sources import pm
from oregon_sync.controller import stage_schema as ss
from oregon_sync.controller.stage_schema import Column, StageSchemaError

HEADER = list(ss.COLUMNS_HEADER)


def col(name="C", dtype="int", length=None, precision=None, scale=None, dt_precision=None, ordinal=1) -> Column:
    return Column(name, ordinal, dtype, length, precision, scale, dt_precision, True)


def schema_rows(table: str, *cols: tuple) -> list[list[str]]:
    """(name, type, length, precision, scale, datetime precision) -> _columns CSV rows (empty = NULL)."""
    return [[table, n, str(i), t, *("" if v is None else str(v) for v in rest), "YES"]
            for i, (n, t, *rest) in enumerate(cols, start=1)]


# ---------- parse_columns ----------

def test_parse_columns_groups_by_table_in_ordinal_order():
    rows = [HEADER, ["T", "B", "2", "varchar", "60", "", "", "", "YES"], ["T", "A", "1", "decimal", "", "19", "4", "", "NO"],
            ["U", "X", "1", "datetime", "", "", "", "3", "YES"]]
    parsed = ss.parse_columns(rows)
    assert parsed == {
        "T": [Column("A", 1, "decimal", None, 19, 4, None, False), Column("B", 2, "varchar", 60, None, None, None, True)],
        "U": [Column("X", 1, "datetime", None, None, None, 3, True)],
    }


def test_parse_columns_accepts_header_in_any_case():
    assert ss.parse_columns([[h.lower() for h in HEADER], ["T", "A", "1", "int", "", "10", "0", "", "YES"]])["T"][0].name == "A"


@pytest.mark.parametrize("rows", [
    [],
    [["TABLE_NAME", "COLUMN_NAME"]],
    [HEADER, ["T", "A", "1", "int"]],
    [HEADER, ["T", "A", "one", "int", "", "", "", "", "YES"]],
    [HEADER, ["T", "A", "1", "int", "", "x", "", "", "YES"]],
    [HEADER, ["T", "A", "1", "int", "", "", "", "", "YES"], ["T", "a", "2", "int", "", "", "", "", "YES"]],
    [HEADER, ["T", "A", "1", "int", "", "", "", "", "YES"], ["T", "B", "1", "int", "", "", "", "", "YES"]],
    [HEADER, ["T", "A", "1", "int", "", "", "", "", "MAYBE"]],
])
def test_parse_columns_rejects_malformed_schema(rows):
    with pytest.raises(StageSchemaError) as info:
        ss.parse_columns(rows)
    assert info.value.code == "STAGE_COLUMNS_INVALID"


# ---------- stage_type ----------

@pytest.mark.parametrize("column, expected", [
    (col(dtype="int", precision=10, scale=0), "int"),
    (col(dtype="bigint"), "bigint"),
    (col(dtype="smallint"), "smallint"),
    (col(dtype="tinyint"), "tinyint"),
    (col(dtype="bit"), "bit"),
    (col(dtype="money", precision=19, scale=4), "money"),
    (col(dtype="smallmoney"), "smallmoney"),
    (col(dtype="float", precision=53), "float"),
    (col(dtype="real", precision=24), "real"),
    (col(dtype="decimal", precision=19, scale=4), "decimal(19,4)"),
    (col(dtype="numeric", precision=19, scale=0), "numeric(19,0)"),
    (col(dtype="varchar", length=60), "varchar(60)"),
    (col(dtype="varchar", length=-1), "varchar(max)"),
    (col(dtype="nvarchar", length=35), "nvarchar(35)"),
    (col(dtype="nvarchar", length=-1), "nvarchar(max)"),
    (col(dtype="char", length=1), "char(1)"),
    (col(dtype="nchar", length=2), "nchar(2)"),
    (col(dtype="binary", length=8), "binary(8)"),
    (col(dtype="varbinary", length=16), "varbinary(16)"),
    (col(dtype="varbinary", length=-1), "varbinary(max)"),
    (col(dtype="datetime", dt_precision=3), "datetime2(6)"),
    (col(dtype="smalldatetime", dt_precision=0), "datetime2(6)"),
    (col(dtype="datetime2", dt_precision=7), "datetime2(6)"),
    (col(dtype="date", dt_precision=0), "date"),
    (col(dtype="time", dt_precision=7), "time(7)"),
    (col(dtype="datetimeoffset", dt_precision=7), "datetimeoffset(7)"),
    (col(dtype="timestamp", length=8), "varbinary(8)"),
    (col(dtype="rowversion"), "varbinary(8)"),
    (col(dtype="text", length=2147483647), "varchar(max)"),
    (col(dtype="ntext", length=1073741823), "nvarchar(max)"),
    (col(dtype="image", length=2147483647), "varbinary(max)"),
    (col(dtype="uniqueidentifier"), "uniqueidentifier"),
    (col(dtype="xml", length=-1), "xml"),
    (col(dtype="VARCHAR", length=10), "varchar(10)"),
])
def test_stage_type_keeps_the_source_type_except_the_documented_ones(column, expected):
    assert ss.stage_type(column) == expected


def test_stage_type_is_stable_on_its_own_output():
    """The drift check reads staging columns back from INFORMATION_SCHEMA and maps them again: same result."""
    back = {"datetime2(6)": col(dtype="datetime2", dt_precision=6), "varbinary(8)": col(dtype="varbinary", length=8),
            "varchar(max)": col(dtype="varchar", length=-1), "decimal(19,4)": col(dtype="decimal", precision=19, scale=4),
            "float": col(dtype="float", precision=53), "time(7)": col(dtype="time", dt_precision=7)}
    for rendered, column in back.items():
        assert ss.stage_type(column) == rendered


@pytest.mark.parametrize("column", [col(dtype="sql_variant"), col(dtype="geography"), col(dtype="hierarchyid"),
                                    col(dtype="varchar", length=None), col(dtype="decimal", precision=None, scale=2)])
def test_stage_type_unknown_or_incomplete_type_raises_typed_error_naming_the_type_only(column):
    with pytest.raises(StageSchemaError) as info:
        ss.stage_type(column)
    assert info.value.code == "STAGE_UNKNOWN_TYPE" and column.data_type in str(info.value)


# ---------- convert_expr ----------

@pytest.mark.parametrize("column, expected", [
    (col("Id", "int"), "TRY_CONVERT(int, CASE WHEN DATALENGTH(l.[Id]) > 0 THEN l.[Id] END)"),
    (col("Fee", "money"), "TRY_CONVERT(money, CASE WHEN DATALENGTH(l.[Fee]) > 0 THEN l.[Fee] END)"),
    (col("Amt", "decimal", precision=19, scale=4),
     "TRY_CONVERT(decimal(19,4), CASE WHEN DATALENGTH(l.[Amt]) > 0 THEN l.[Amt] END)"),
    (col("Name", "varchar", length=60), "TRY_CONVERT(varchar(60), CASE WHEN DATALENGTH(l.[Name]) > 0 THEN l.[Name] END)"),
    (col("Seen", "datetime"), "TRY_CONVERT(datetime2(6), CASE WHEN DATALENGTH(l.[Seen]) > 0 THEN l.[Seen] END, 126)"),
    (col("Dob", "date"), "TRY_CONVERT(date, CASE WHEN DATALENGTH(l.[Dob]) > 0 THEN l.[Dob] END, 126)"),
    (col("At", "datetimeoffset", dt_precision=7),
     "TRY_CONVERT(datetimeoffset(7), CASE WHEN DATALENGTH(l.[At]) > 0 THEN l.[At] END, 127)"),
    (col("T", "time", dt_precision=7), "TRY_CONVERT(time(7), CASE WHEN DATALENGTH(l.[T]) > 0 THEN l.[T] END)"),
    (col("Stamp", "varbinary", length=16),
     "TRY_CONVERT(varbinary(16), CAST(CASE WHEN DATALENGTH(l.[Stamp]) > 0 THEN l.[Stamp] END AS varchar(max)), 2)"),
    (col("Ts", "timestamp", length=8),
     "TRY_CONVERT(varbinary(8), CAST(CASE WHEN DATALENGTH(l.[Ts]) > 0 THEN l.[Ts] END AS varchar(max)), 2)"),
    (col("Voided", "bit"),
     "CASE WHEN l.[Voided] IN (N'1', N'True') THEN CAST(1 AS bit) WHEN l.[Voided] IN (N'0', N'False') THEN CAST(0 AS bit) END"),
])
def test_convert_expr_per_type_family(column, expected):
    assert ss.convert_expr(column) == expected


def test_convert_expr_rejects_unsafe_column_name():
    with pytest.raises(StageSchemaError) as info:
        ss.convert_expr(col("A]; DROP TABLE x--", "int"))
    assert info.value.code == "STAGE_BAD_IDENTIFIER" and "DROP" not in str(info.value)


# ---------- DDL ----------

def test_create_table_sql_same_columns_nullable_with_key_index():
    cols = [col("PatientRaceId", "int", ordinal=1), col("Note", "text", ordinal=2), col("Seen", "datetime", ordinal=3)]
    assert ss.create_table_sql("PatientRace", cols, key="PatientRaceId") == (
        "IF OBJECT_ID(N'dbo.[PatientRace]', N'U') IS NULL\nBEGIN\n"
        "    CREATE TABLE dbo.[PatientRace] ([PatientRaceId] int NULL, [Note] varchar(max) NULL, [Seen] datetime2(6) NULL);\n"
        "    CREATE UNIQUE CLUSTERED INDEX [ux_key] ON dbo.[PatientRace] ([PatientRaceId]);\nEND;")


def test_create_table_sql_without_key_has_no_index():
    sql = ss.create_table_sql("ehr_s01_problems", [col("a", "nvarchar", length=-1)], schema="ehr")
    assert sql == ("IF OBJECT_ID(N'ehr.[ehr_s01_problems]', N'U') IS NULL\nBEGIN\n"
                   "    CREATE TABLE ehr.[ehr_s01_problems] ([a] nvarchar(max) NULL);\nEND;")


def test_landing_table_is_recreated_with_text_columns():
    assert ss.landing_table_sql("Employer", [col("EmployerId", "int"), col("Name", "varchar", length=60)]) == (
        "DROP TABLE IF EXISTS land.[Employer];\n"
        "CREATE TABLE land.[Employer] ([EmployerId] nvarchar(max) NULL, [Name] nvarchar(max) NULL);")


@pytest.mark.parametrize("name", ["", "1abc", "a b", "a-b", "a]b", "a'b", "a;b", "é"])
def test_ddl_rejects_identifiers_outside_the_plain_pattern(name):
    with pytest.raises(StageSchemaError) as info:
        ss.create_table_sql(name or "T", [col(name or "x y", "int")])
    assert info.value.code == "STAGE_BAD_IDENTIFIER"


def test_ddl_rejects_unknown_schema():
    with pytest.raises(StageSchemaError):
        ss.create_table_sql("T", [col()], schema="sys")


# ---------- drift ----------

def _cols(*spec):
    return [col(n, t, length=ln, ordinal=i) for i, (n, t, ln) in enumerate(spec, start=1)]


def test_drift_none_when_staging_matches_shipped_schema_ignoring_name_case():
    shipped = {"T": _cols(("A", "int", None), ("B", "datetime", None))}
    existing = {"T": [col("a", "int", ordinal=1), col("B", "datetime2", dt_precision=6, ordinal=2)]}
    assert ss.drifted(shipped, existing) == []


def test_drift_tables_not_yet_in_staging_are_not_drift():
    assert ss.drifted({"T": _cols(("A", "int", None))}, {}) == []


@pytest.mark.parametrize("existing", [
    _cols(("A", "int", None)),                                       # column added in the source
    _cols(("A", "int", None), ("B", "varchar", 10), ("C", "int", None)),  # column removed in the source
    _cols(("A", "int", None), ("B", "varchar", 20)),                 # retyped
    _cols(("B", "varchar", 10), ("A", "int", None)),                 # reordered
])
def test_drift_detected_per_table(existing):
    shipped = {"T": _cols(("A", "int", None), ("B", "varchar", 10)), "U": _cols(("X", "int", None))}
    assert ss.drifted(shipped, {"T": existing, "U": _cols(("X", "int", None))}) == ["T"]


def test_header_matches_schema_order_ignoring_case():
    cols = _cols(("A", "int", None), ("B", "int", None))
    assert ss.header_matches(["a", "B"], cols)
    assert not ss.header_matches(["B", "A"], cols)
    assert not ss.header_matches(["A"], cols)


# ---------- EHR identifiers ----------

@pytest.mark.parametrize("raw, expected", [
    ("Client Record Number 1", "Client_Record_Number_1"),
    ("src_ehr_mrn", "src_ehr_mrn"),
    ("DOB", "DOB"),
    ("Blood Pressure (sys/dia)", "Blood_Pressure__sys_dia_"),
    ("1st Value", "_1st_Value"),
])
def test_ehr_identifier_replaces_every_non_identifier_character(raw, expected):
    assert ss.ehr_identifier(raw) == expected


@pytest.mark.parametrize("header", [["a b", "a_b"], ["A", "a"], ["x", "sync_run_id"], [""], ["x" * 129]])
def test_ehr_header_rejects_collisions_and_empty_names(header):
    with pytest.raises(StageSchemaError) as info:
        ss.ehr_header(header)
    assert info.value.code == "STAGE_BAD_IDENTIFIER"


def test_ehr_patient_column_is_the_pm_patient_id_of_every_per_patient_query():
    """The signed-off EHR queries name the PM PatientId 'Client Record Number 1'; the two lookup queries (no patient data)
    have no such column - their tables are replaced by the batch stamp instead."""
    from ehr_bridge import clinical_extract
    pack = Path(ss.__file__).resolve().parents[2] / "sql" / "oregon_migration_queries" / "3_ehr_extract"
    jobs = clinical_extract.query_jobs(clinical_extract.segment_files(pack, []))
    assert ss.ehr_identifier("Client Record Number 1") == ss.EHR_PATIENT_COLUMN
    with_patient = {j["key"] for j in jobs if re.search(r'pm_patient_id\s+AS "Client Record Number 1"', j["sql"])}
    assert with_patient == {j["key"] for j in jobs if j["per_patient"]}
    assert {j["key"] for j in jobs} - with_patient == {"EHR_S05_vitals_B", "EHR_S06_social_history_B"}


def test_ehr_table_name_is_the_lower_cased_file_stem():
    assert ss.ehr_table("EHR_S05_vitals_A") == "ehr_s05_vitals_a"


# ---------- schema round trip through the box ----------

def test_source_columns_sql_reloads_the_run_schema_in_one_transaction():
    sql = ss.source_columns_sql("r1", "/data/sync/r1/_columns.csv")
    assert sql.index("BEGIN TRANSACTION") < sql.index("BULK INSERT #columns FROM '/data/sync/r1/_columns.csv'")
    assert sql.index("DELETE FROM stage.source_columns WHERE run_id = N'r1'") < sql.index("INSERT stage.source_columns")
    assert sql.rstrip().endswith("COMMIT TRANSACTION;") and "SET XACT_ABORT ON" in sql
    assert "FIRSTROW = 2" in sql and "CODEPAGE = '65001'" in sql


@pytest.mark.parametrize("run_id, path", [("r1'; DROP", "/data/x.csv"), ("r1", "/data/x'.csv"), ("r1", "rel/x.csv"),
                                          ("r1", "/data/../etc/x.csv")])
def test_source_columns_sql_rejects_unsafe_values(run_id, path):
    with pytest.raises(StageSchemaError) as info:
        ss.source_columns_sql(run_id, path)
    assert "DROP" not in str(info.value)


def test_schema_sql_reads_run_schema_and_existing_staging_columns():
    sql = ss.schema_sql("r1")
    assert "FROM stage.source_columns WHERE run_id = N'r1'" in sql
    assert "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA IN (N'dbo', N'ehr')" in sql
    assert not re.search(r"(?i)\b(INSERT|UPDATE|DELETE|CREATE|DROP|TRUNCATE)\b", sql)


def test_parse_schema_splits_source_and_existing_columns():
    lines = ["S\tT\tA\t1\tint\t\t10\t0\t\tYES", "S\tT\tB\t2\tvarchar\t60\t\t\t\tYES", "",
             "E\tdbo.T\tA\t1\tint\t\t10\t0\t\tYES", "E\tehr.ehr_s01_x\tq\t1\tnvarchar\t-1\t\t\t\tYES\r\n"]
    source, existing = ss.parse_schema(lines)
    assert [c.name for c in source["T"]] == ["A", "B"] and source["T"][1].max_length == 60
    assert set(existing) == {"dbo.T", "ehr.ehr_s01_x"} and existing["ehr.ehr_s01_x"][0].max_length == -1


def test_parse_schema_rejects_unexpected_output():
    with pytest.raises(StageSchemaError) as info:
        ss.parse_schema(["Msg 208, Level 16, State 1"])
    assert info.value.code == "STAGE_SCHEMA_OUTPUT" and "208" not in str(info.value)


# ---------- the table spec ----------

def test_table_spec_handles_every_table_the_agent_ships_exactly_once():
    tables = [s.table for s in ss.TABLES]
    assert len(tables) == len(set(tables))
    assert set(tables) == set(pm.PM_TABLES) | set(pm.PM_REFERENCE)


def test_table_spec_keys_and_kinds_match_the_agent():
    for spec in ss.TABLES:
        if spec.table in pm.PM_REFERENCE:
            assert (spec.kind, spec.key) == (ss.REFERENCE, pm.REFERENCE_KEY[spec.table]), spec.table
        elif spec.table in pm.SHARED_TABLES:
            assert (spec.kind, spec.key) == (ss.SHARED, pm.PRIMARY_KEY[spec.table]), spec.table
        else:
            assert (spec.kind, spec.key) == (ss.PATIENT, pm.PRIMARY_KEY[spec.table]), spec.table
    assert not any(s.owner or s.via or s.only for s in ss.TABLES if s.kind != ss.PATIENT)


def test_table_spec_ownership_paths_are_the_agents_patient_key_paths():
    for spec in (s for s in ss.TABLES if s.kind == ss.PATIENT):
        path = pm.PATIENT_KEY[spec.table]
        assert f"[{spec.owner}]" in path, spec.table
        if spec.via:
            assert f"JOIN [dbo].[{spec.via}]" in path and ss.SPEC[spec.via].owner == "PatientProfileId", spec.table
        else:
            assert f"FROM [dbo].[{spec.table}]" in path and "JOIN" not in path, spec.table
        if spec.only:
            assert f"[{spec.only[0]}] = {spec.only[1]}" in path, spec.table
    assert [s.table for s in ss.TABLES if s.only] == ["Appointments"]


def test_table_spec_deletes_children_before_parents():
    order = [s.table for s in ss.TABLES]
    for spec in ss.TABLES:
        if spec.via:
            assert order.index(spec.table) < order.index(spec.via), spec.table
    patient = [s.table for s in ss.TABLES if s.kind == ss.PATIENT]
    assert patient[-1] == "PatientProfile"


def test_columns_header_is_the_agents():
    assert ss.COLUMNS_HEADER == pm.COLUMNS_HEADER


# ---------- the module runs on the box ----------

def test_module_parses_as_python_3_10_and_imports_stdlib_only():
    """stage_schema.py is shipped to the box and run by its python3 (3.10): no newer syntax, no third-party import."""
    source = Path(ss.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source, feature_version=(3, 10))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert imported <= {"__future__", "re", "dataclasses", "collections", "typing"}, imported
    assert max(len(line) for line in source.splitlines()) <= 130


def test_errors_carry_code_and_table_only():
    err = StageSchemaError("STAGE_SCHEMA_DRIFT", "PatientProfile")
    assert (err.code, err.table, str(err)) == ("STAGE_SCHEMA_DRIFT", "PatientProfile", "STAGE_SCHEMA_DRIFT table=PatientProfile")


# ---------- load_sql ----------

TABLE_COLUMNS = {  # synthetic source schema: (name, type, length, precision, scale)
    "PatientProfile": [("PatientProfileId", "int"), ("PatientId", "varchar", 20), ("Last", "varchar", 60),
                       ("Birthdate", "datetime")],
    "PatientRace": [("PatientRaceId", "int"), ("PatientProfileId", "int")],
    "Guarantor": [("GuarantorId", "int"), ("Last", "varchar", 60)],
    "Employer": [("EmployerId", "int"), ("Name", "varchar", 60)],
    "PatientContacts": [("PatientContactsId", "int"), ("Last", "varchar", 60)],
    "PatientRelationship": [("PatientRelationshipId", "numeric", None, 19, 0), ("PatientProfileId", "int"),
                            ("Type", "smallint"), ("RelatedPartyId", "int")],
    "PatientInsurance": [("PatientInsuranceId", "int"), ("PatientProfileId", "int"), ("Inactive", "bit")],
    "Appointments": [("AppointmentsId", "int"), ("ApptKind", "int"), ("OwnerId", "int"), ("Notes", "text")],
    "PatientVisit": [("PatientVisitId", "int"), ("PatientProfileId", "int")],
    "PatientVisitDiags": [("PatientVisitDiagsId", "int"), ("PatientVisitId", "int")],
    "PatientVisitProcs": [("PatientVisitProcsId", "int"), ("PatientVisitId", "int"), ("TotalFee", "money"),
                          ("Stamp", "varbinary", 16)],
    **{t: [(pm.REFERENCE_KEY[t], "int"), ("Description", "varchar", 255)] for t in pm.PM_REFERENCE},
}
EHR_HEADERS = {
    "EHR_S01_problems": ["Record Number Category 1", "Client Record Number 1", "Problem Name", "src_ehr_mrn"],
    "EHR_S05_vitals_B": ["HDID", "NAME", "DESCRIPTION"],
}
FOLDER = "/data/sync/r1/b0001"


def columns_rows() -> list[list[str]]:
    """The _columns CSV (header first) of the synthetic source schema."""
    rows = [HEADER]
    for table, cols in TABLE_COLUMNS.items():
        for i, (name, dtype, *rest) in enumerate(cols, start=1):
            length, precision, scale = (list(rest) + [None, None, None])[:3]
            rows.append([table, name, str(i), dtype, *("" if v is None else str(v) for v in (length, precision, scale)), "",
                         "YES"])
    return rows


def source_schema() -> dict[str, list[Column]]:
    return ss.parse_columns(columns_rows())


def pm_headers(include_reference: bool = True) -> dict[str, list[str]]:
    headers = {t: [c[0] for c in TABLE_COLUMNS[t]] for t in pm.PM_TABLES}
    if include_reference:
        headers.update({f"ref_{t}": [c[0] for c in TABLE_COLUMNS[t]] for t in pm.PM_REFERENCE})
        headers["ref__columns"] = HEADER
    return headers


def batch(**overrides) -> ss.BatchFiles:
    values = {"run_id": "r1", "batch_id": "b0001", "patient_ids": (1002, 1001), "folder": FOLDER, "pm": pm_headers(),
              "ehr": EHR_HEADERS, "include_reference": True, **overrides}
    return ss.BatchFiles(**values)


def load(**overrides) -> str:
    return ss.load_sql(batch(**overrides), source_schema(), {})


def reported(rendered: str) -> list[str]:
    """What INFORMATION_SCHEMA reports (DATA_TYPE, length, precision, scale, datetime precision) for a staging type."""
    base, _, arg = rendered.rstrip(")").partition("(")
    if base in ("varchar", "nvarchar", "varbinary", "char", "nchar", "binary"):
        return [base, "-1" if arg == "max" else arg, "", "", ""]
    if base in ("decimal", "numeric"):
        precision, scale = arg.split(",")
        return [base, "", precision, scale, ""]
    return [base, "", "", "", arg if base in ("datetime2", "time", "datetimeoffset") else ""]


def test_load_sql_is_one_transaction_with_xact_abort():
    sql = load()
    assert sql.count("BEGIN TRANSACTION;") == 1 and sql.count("COMMIT TRANSACTION;") == 1 and "ROLLBACK" not in sql
    assert sql.index("SET XACT_ABORT ON;") < sql.index("BEGIN TRANSACTION;")
    begin, commit = sql.index("BEGIN TRANSACTION;"), sql.index("COMMIT TRANSACTION;")
    for statement in ("DELETE ", "INSERT ", "BULK INSERT ", "CREATE TABLE dbo.", "DROP TABLE"):
        positions = [m.start() for m in re.finditer(re.escape(statement), sql)]
        assert positions and all(begin < p < commit for p in positions), statement
    assert commit < sql.index("SELECT CONCAT(N'@@TABLE=', table_name") < sql.index("SELECT N'@@DONE';")
    assert sql.startswith("-- load of run r1 batch b0001: 2 patients, 16 PM and 2 EHR files\n:on error exit\n")


def test_every_batch_after_the_first_checks_the_transaction_is_still_open():
    sql = load()
    assert sql.endswith("\nGO\n")
    batches = sql[:-len("\nGO\n")].split("\nGO\n")
    inside = batches[1:-1]  # after BEGIN ... up to the COMMIT batch; the last one only prints the markers
    assert "BEGIN TRANSACTION;" in batches[0] and "COMMIT TRANSACTION;" in inside[-1]
    assert all(b.startswith(ss._GUARD) for b in inside)
    assert "@@DONE" in batches[-1] and ss._GUARD not in batches[-1]


def test_owner_deletes_go_children_first_and_precede_every_insert():
    sql = load()
    first_insert = sql.index("INSERT dbo.")
    order = []
    for m in re.finditer(r"DELETE t FROM dbo\.\[(\w+)\] t\n WHERE (.*?);", sql, re.S):
        if "#batch_ids" in m.group(2):
            order.append(m.group(1))
            assert m.start() < first_insert
    assert order == [s.table for s in ss.TABLES if s.kind == ss.PATIENT]


def test_ownership_paths_in_staging():
    sql = load()
    assert ("DELETE t FROM dbo.[Appointments] t\n WHERE t.[ApptKind] = 1 AND t.[OwnerId] IN "
            "(SELECT patient_profile_id FROM #batch_ids);") in sql
    assert ("DELETE t FROM dbo.[PatientVisitDiags] t\n WHERE t.[PatientVisitId] IN (SELECT v.[PatientVisitId] FROM "
            "dbo.[PatientVisit] v\n     WHERE v.[PatientProfileId] IN (SELECT patient_profile_id FROM #batch_ids));") in sql
    assert ("DELETE t FROM dbo.[PatientProfile] t\n WHERE t.[PatientProfileId] IN "
            "(SELECT patient_profile_id FROM #batch_ids);") in sql


def test_every_table_deletes_its_shipped_keys_right_before_inserting():
    sql = load()
    for spec in ss.TABLES:
        key_delete = sql.index(f"DELETE t FROM dbo.[{spec.table}] t WHERE t.[{spec.key}] IN (SELECT TRY_CONVERT(")
        insert = sql.index(f"INSERT dbo.[{spec.table}] (")
        assert key_delete < insert and "\nGO\n" not in sql[key_delete:insert], spec.table


def test_shared_and_reference_tables_are_never_deleted_by_patient():
    sql = load()
    for spec in (s for s in ss.TABLES if s.kind != ss.PATIENT):
        deletes = re.findall(rf"DELETE t FROM dbo\.\[{spec.table}\] t(.*?);", sql, re.S)
        assert len(deletes) == 1 and "#batch_ids" not in deletes[0], spec.table


def test_rows_are_inserted_with_the_conversion_of_each_column_and_counted():
    sql = load()
    assert ("INSERT dbo.[PatientVisitProcs] ([PatientVisitProcsId], [PatientVisitId], [TotalFee], [Stamp])\n"
            "SELECT TRY_CONVERT(int, CASE WHEN DATALENGTH(l.[PatientVisitProcsId]) > 0 THEN l.[PatientVisitProcsId] END),\n"
            ) in sql
    assert "TRY_CONVERT(varbinary(16), CAST(CASE WHEN DATALENGTH(l.[Stamp]) > 0 THEN l.[Stamp] END AS varchar(max)), 2)" in sql
    assert "IF @loaded <> @landed THROW 50002, N'@@ERROR=LOAD_ROW_MISMATCH TABLE=PatientVisitProcs', 1;" in sql
    assert "VALUES (2, N'PatientVisitProcs', @landed, @loaded, @nulled);" in sql  # seq = TABLES order
    assert "SET @loaded = @@ROWCOUNT;" in sql


def test_staging_tables_created_if_missing_landing_tables_recreated_and_bulk_loaded():
    sql = load()
    for spec in ss.TABLES:
        assert f"IF OBJECT_ID(N'dbo.[{spec.table}]', N'U') IS NULL" in sql, spec.table
        assert f"CREATE UNIQUE CLUSTERED INDEX [ux_key] ON dbo.[{spec.table}] ([{spec.key}]);" in sql
        assert f"DROP TABLE IF EXISTS land.[{spec.table}];" in sql
    assert f"BULK INSERT land.[PatientVisit] FROM '{FOLDER}/pm/PatientVisit.csv' WITH ({ss.BULK_OPTIONS});" in sql
    assert f"BULK INSERT land.[MedLists] FROM '{FOLDER}/pm/ref_MedLists.csv' WITH ({ss.BULK_OPTIONS});" in sql
    assert f"BULK INSERT land.[ehr_s01_problems] FROM '{FOLDER}/ehr/EHR_S01_problems.csv' WITH (" in sql
    assert ss.BULK_OPTIONS == ("FORMAT = 'CSV', FIRSTROW = 2, FIELDQUOTE = '\"', FIELDTERMINATOR = ',', CODEPAGE = '65001', "
                               "ROWTERMINATOR = '0x0a', KEEPNULLS, TABLOCK, MAXERRORS = 0")


def test_ehr_rows_replaced_by_pm_patient_id_or_by_batch_stamp():
    sql = load()
    assert ("DELETE t FROM ehr.[ehr_s01_problems] t\n WHERE t.[Client_Record_Number_1] IN (SELECT pm_patient_id FROM #pm_ids)\n"
            "    OR t.[Client_Record_Number_1] IN (SELECT l.[Client_Record_Number_1] FROM land.[ehr_s01_problems] l);") in sql
    assert "DELETE FROM ehr.[ehr_s05_vitals_b] WHERE [sync_run_id] = N'r1' AND [sync_batch_id] = N'b0001';" in sql
    assert ("CREATE TABLE ehr.[ehr_s01_problems] ([Record_Number_Category_1] nvarchar(max) NULL, "
            "[Client_Record_Number_1] nvarchar(max) NULL, [Problem_Name] nvarchar(max) NULL, [src_ehr_mrn] nvarchar(max) NULL, "
            "[sync_run_id] varchar(64) NULL, [sync_batch_id] varchar(64) NULL);") in sql
    # PM PatientIds captured before the PM rows are replaced and again after: an id changed in PM still finds old rows
    captures = [m.start() for m in re.finditer(r"INSERT #pm_ids", sql)]
    assert len(captures) == 2
    assert captures[0] < sql.index("DELETE t FROM dbo.[PatientProfile] t\n WHERE")
    assert sql.index("INSERT dbo.[PatientProfile] (") < captures[1] < sql.index("DELETE t FROM ehr.[ehr_s01_problems]")


def test_no_ehr_files_no_ehr_statements():
    sql = load(ehr={})
    assert "ehr." not in sql and "INSERT #pm_ids" not in sql


def test_bookkeeping_written_inside_the_transaction_after_the_loads():
    sql = load()
    commit = sql.index("COMMIT TRANSACTION;")
    for statement in ("DELETE FROM stage.batch_log WHERE run_id = N'r1' AND batch_id = N'b0001';",
                      "INSERT stage.batch_log (run_id, batch_id, table_name, rows_landed, rows_loaded, conversion_nulls",
                      "DELETE FROM stage.patient_batch WHERE patient_profile_id IN (SELECT patient_profile_id FROM #batch_ids);",
                      "INSERT stage.patient_batch (patient_profile_id, run_id, batch_id, loaded_at)"):
        assert sql.index("INSERT ehr.[ehr_s05_vitals_b]") < sql.index(statement) < commit, statement


def test_patient_ids_are_inserted_in_chunks_of_1000():
    sql = load(patient_ids=tuple(range(1, 2501)))
    inserts = re.findall(r"INSERT #batch_ids \(patient_profile_id\) VALUES (.*?);", sql)
    assert [len(i.split(", ")) for i in inserts] == [1000, 1000, 500]
    assert inserts[0].startswith("(1), (2)") and inserts[2].endswith("(2500)")


def test_reference_tables_only_with_include_reference():
    sql = load(pm=pm_headers(include_reference=False), include_reference=False)
    assert "MedLists" not in sql and "INSERT dbo.[Employer] (" in sql


def test_load_sql_is_deterministic_and_carries_no_sqlcmd_variable():
    assert load() == load() and "$(" not in load()


@pytest.mark.parametrize("overrides, code, table", [
    ({"pm": {k: v for k, v in pm_headers().items() if k != "PatientRace"}}, "STAGE_FILE_MISSING", "PatientRace"),
    ({"pm": {k: v for k, v in pm_headers().items() if k != "ref__columns"}}, "STAGE_FILE_MISSING", "ref__columns"),
    ({"pm": {**pm_headers(), "Other": ["a"]}}, "STAGE_UNEXPECTED_FILE", "Other"),
    ({"include_reference": False}, "STAGE_UNEXPECTED_FILE", "ref_ApptType"),
    ({"pm": {**pm_headers(), "PatientRace": ["PatientProfileId", "PatientRaceId"]}}, "STAGE_SCHEMA_DRIFT", "PatientRace"),
    ({"pm": {**pm_headers(), "Employer": ["EmployerId", "Name", "Added"]}}, "STAGE_SCHEMA_DRIFT", "Employer"),
    ({"ehr": {"EHR_S01_problems": ["a b", "a_b"]}}, "STAGE_BAD_IDENTIFIER", "ehr_s01_problems"),
])
def test_load_sql_refuses_batches_it_cannot_load_exactly(overrides, code, table):
    with pytest.raises(StageSchemaError) as info:
        load(**overrides)
    assert (info.value.code, info.value.table) == (code, table)


def test_load_sql_refuses_a_table_missing_from_the_run_schema():
    source = {t: c for t, c in source_schema().items() if t != "Guarantor"}
    with pytest.raises(StageSchemaError) as info:
        ss.load_sql(batch(), source, {})
    assert (info.value.code, info.value.table) == ("STAGE_COLUMNS_MISSING", "Guarantor")


def test_load_sql_refuses_when_staging_drifted_from_the_shipped_schema():
    existing = {"dbo.PatientVisit": [col("PatientVisitId", "int", ordinal=1)],                      # a column added since
                "dbo.Employer": [col("EmployerId", "int", ordinal=1), col("Name", "varchar", length=60, ordinal=2)]}
    with pytest.raises(StageSchemaError) as info:
        ss.load_sql(batch(), source_schema(), existing)
    assert (info.value.code, info.value.table) == ("STAGE_SCHEMA_DRIFT", "PatientVisit")
    ehr = {"ehr.ehr_s05_vitals_b": [col("HDID", "nvarchar", length=-1)]}
    with pytest.raises(StageSchemaError) as info:
        ss.load_sql(batch(), source_schema(), ehr)
    assert (info.value.code, info.value.table) == ("STAGE_SCHEMA_DRIFT", "ehr_s05_vitals_b")


def test_load_sql_accepts_staging_created_by_an_earlier_load():
    """Second load of a run: the staging tables exist as the first load created them - no drift, same script."""
    staged = {}
    for table, cols in source_schema().items():
        rows = [[table, c.name, str(c.ordinal), *reported(ss.stage_type(c)), "YES"] for c in cols]
        staged[f"dbo.{table}"] = ss.parse_columns([HEADER, *rows])[table]
    for stem, header in EHR_HEADERS.items():
        table = ss.ehr_table(stem)
        cols = ss.ehr_columns(ss.ehr_header(header))
        rows = [[table, c.name, str(c.ordinal), *reported(ss.stage_type(c)), "YES"] for c in cols]
        staged[f"ehr.{table}"] = ss.parse_columns([HEADER, *rows])[table]
    assert ss.load_sql(batch(), source_schema(), staged) == load()


@pytest.mark.parametrize("overrides", [
    {"patient_ids": ()}, {"patient_ids": (True,)}, {"patient_ids": (0,)}, {"patient_ids": (-1,)}, {"patient_ids": ("1",)},
    {"run_id": "r1'; DROP TABLE x--"}, {"batch_id": "$(rm)"}, {"folder": "/data/sync/r1/b'0001"},
])
def test_load_sql_refuses_unsafe_values(overrides):
    with pytest.raises(StageSchemaError) as info:
        load(**overrides)
    assert "DROP" not in str(info.value) and "rm" not in str(info.value)
