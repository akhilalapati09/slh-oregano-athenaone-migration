"""Unit tests for oregon_sync/agent/sources/pm.py and the generated PM SQL. Synthetic data only; the database is a fake
DB-API connection that records every statement, nothing touches a real server.
   py -m pytest oregon_sync/agent -q"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import hashlib
import re
import uuid
from decimal import Decimal

import pytest

from oregon_sync.agent.sources import pm
from oregon_sync.agent.sources.pm import PatientRef, PmSource, PmSourceError, row_fingerprint
from oregon_sync.agent.sql import build_pm_sql

SECRET = "TESTPATIENT"


class FakeCursor:
    """Records (sql, params); answers through `respond(sql, params) -> (column names, rows)`. fetchall is forbidden."""

    def __init__(self, respond):
        self.respond = respond
        self.calls: list[tuple[str, tuple | None]] = []
        self.description = None
        self.closed = False
        self._rows: list[tuple] = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        names, rows = self.respond(sql, params)
        self.description = [(n, None, None, None, None, None, None) for n in names] if names is not None else None
        self._rows = list(rows)

    def fetchmany(self, size):
        out, self._rows = self._rows[:size], self._rows[size:]
        return out

    def fetchall(self):
        raise AssertionError("fetchall must not be used: results are streamed")

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, respond):
        self.cursor_obj = FakeCursor(respond)
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


def _table(sql: str) -> str:
    return re.search(r"FROM \[dbo\]\.\[(\w+)\] t\b", sql).group(1)


def _session_or(respond):
    def answer(sql, params):
        if sql.startswith("SET "):
            return None, []
        return respond(sql, params)
    return answer


def _extract_responder(sql, params):
    """One row per requested patient per table; shared tables answer the same row (pk 7) to every statement."""
    table = _table(sql)
    pk = pm.PRIMARY_KEY[table]
    if table in pm.SHARED_TABLES:
        return (pk, "Note"), [(7, "shared")]
    return (pk, "Note", "Seen"), [(pid * 10, f"{SECRET} {pid}", dt.datetime(1970, 1, 15, 8, 30)) for pid in params]


def _source(respond):
    conn = FakeConnection(_session_or(respond))
    return PmSource(lambda: conn), conn


def _read_gz(path) -> list[list[str]]:
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        return list(csv.reader(fh))


# ---------- extract: ids only as bind parameters, never in SQL text ----------

def test_extract_binds_ids_never_string_sql(tmp_path):
    ids = [900001, 900002, 900003]
    src, conn = _source(_extract_responder)
    src.extract(ids, tmp_path)
    calls = conn.cursor_obj.calls
    assert calls, "no statements recorded"
    for sql, _ in calls:
        assert re.match(r"(SELECT|SET) ", sql), sql
        assert not re.search(r"(?i)\b(INSERT|UPDATE|DELETE|CREATE|INTO)\b|#", sql), sql
        assert not any(str(i) in sql for i in ids), sql
    selects = [(sql, params) for sql, params in calls if sql.startswith("SELECT")]
    assert len(selects) == len(pm.PM_TABLES)
    for sql, params in selects:
        assert tuple(params) == tuple(ids)
        assert sql.count(pm.PARAM_MARKER) == len(ids)


def test_extract_2500_ids_make_three_statements_per_table_each_id_bound_once(tmp_path):
    ids = list(range(1, 2501))
    src, conn = _source(_extract_responder)
    src.extract(ids, tmp_path)
    selects = [(sql, params) for sql, params in conn.cursor_obj.calls if sql.startswith("SELECT")]
    for table in pm.PM_TABLES:
        mine = [(sql, params) for sql, params in selects if _table(sql) == table]
        assert len(mine) == 3, table
        bound = [i for _, params in mine for i in params]
        assert sorted(bound) == ids, table
        assert all(len(params) <= pm.IDS_PER_STATEMENT and sql.count(pm.PARAM_MARKER) == len(params) for sql, params in mine)


def test_extract_sends_session_settings_first_and_closes_cursor_and_connection(tmp_path):
    src, conn = _source(_extract_responder)
    src.extract([1], tmp_path)
    sent = [sql for sql, _ in conn.cursor_obj.calls]
    assert tuple(sent[:3]) == pm.SESSION_SQL == (
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED", "SET LOCK_TIMEOUT 30000", "SET NOCOUNT ON")
    assert conn.cursor_obj.closed and conn.closed


def test_extract_writes_one_gzip_csv_per_table_with_header_and_returns_counts(tmp_path):
    src, _ = _source(_extract_responder)
    counts = src.extract([3, 1, 2, 3], tmp_path)
    assert set(counts) == set(pm.PM_TABLES)
    rows = _read_gz(tmp_path / "PatientVisit.csv.gz")
    assert rows[0] == ["PatientVisitId", "Note", "Seen"]
    assert rows[1:] == [["10", f"{SECRET} 1", "1970-01-15T08:30:00"], ["20", f"{SECRET} 2", "1970-01-15T08:30:00"],
                        ["30", f"{SECRET} 3", "1970-01-15T08:30:00"]]
    assert counts["PatientVisit"] == 3
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(f"{t}.csv.gz" for t in pm.PM_TABLES)


def test_extract_writes_shared_rows_once_across_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "IDS_PER_STATEMENT", 2)
    src, _ = _source(_extract_responder)
    counts = src.extract([1, 2, 3, 4, 5], tmp_path)
    for table in pm.SHARED_TABLES:
        assert counts[table] == 1 and _read_gz(tmp_path / f"{table}.csv.gz")[1:] == [["7", "shared"]], table
    assert counts["PatientProfile"] == 5


def test_extract_table_without_rows_still_gets_header_only_file(tmp_path):
    src, _ = _source(lambda sql, params: ((pm.PRIMARY_KEY[_table(sql)], "Note"), []))
    counts = src.extract([1], tmp_path)
    assert counts["PatientRace"] == 0
    assert _read_gz(tmp_path / "PatientRace.csv.gz") == [["PatientRaceId", "Note"]]


def test_extract_writes_none_empty_bytes_hex_decimal_plain_and_lf_line_ends(tmp_path):
    row = (1, None, b"\x00\xff", Decimal("0E-8"), True, dt.date(1970, 1, 15), 'a,"b"\nc')
    src, _ = _source(lambda sql, params: ((pm.PRIMARY_KEY[_table(sql)], "N", "B", "D", "F", "Dob", "T"), [row]))
    src.extract([1], tmp_path)
    raw = gzip.decompress((tmp_path / "PatientRace.csv.gz").read_bytes()).decode("utf-8")
    assert "\r" not in raw.replace('a,"b"\nc', "")
    assert _read_gz(tmp_path / "PatientRace.csv.gz")[1] == ["1", r"\N", "00ff", "0.00000000", "1", "1970-01-15", 'a,"b"\nc']


# value -> extract text: NULL is the sentinel \N, '' an empty field, a leading backslash doubled
CSV_TEXT = [(None, r"\N"), ("", ""), (" ", " "), (r"\N", r"\\N"), (r"\\N", r"\\\N"), ("\\", "\\\\"), (r"a\N", r"a\N"),
            ("x", "x"), (0, "0"), (b"", ""), (Decimal("0"), "0")]


@pytest.mark.parametrize("value, text", CSV_TEXT)
def test_csv_value_writes_null_as_sentinel_and_escapes_a_leading_backslash(value, text):
    """The staging loader decodes this again (oregon_sync/controller/stage_schema.convert_expr)."""
    assert pm.csv_value(value) == text


def test_snapshot_fingerprints_are_computed_on_values_not_on_csv_text():
    """The NULL sentinel is a CSV-text rule only: fingerprints still tell NULL, '' and the text \\N apart, as before."""
    assert len({row_fingerprint([None]), row_fingerprint([""]), row_fingerprint([r"\N"])}) == 3
    payload = '[null,["s","\\\\x"]]'  # JSON of the typed values, independent of csv_value
    assert row_fingerprint([None, "\\x"]) == hashlib.sha256(payload.encode("ascii")).hexdigest()


def test_extract_rejects_empty_batch(tmp_path):
    src, conn = _source(_extract_responder)
    with pytest.raises(ValueError):
        src.extract([], tmp_path)
    assert not conn.cursor_obj.calls


def test_extract_failure_leaves_no_partial_file_and_hides_driver_text(tmp_path):
    def respond(sql, params):
        if _table(sql) == "Guarantor":
            raise RuntimeError(f"conversion failed for value '{SECRET}'")
        return _extract_responder(sql, params)

    src, conn = _source(respond)
    with pytest.raises(PmSourceError) as info:
        src.extract([1], tmp_path)
    assert SECRET not in str(info.value) and "Guarantor" in str(info.value) and "RuntimeError" in str(info.value)
    assert not (tmp_path / "Guarantor.csv.gz").exists()
    assert not list(tmp_path.glob("*.part"))
    assert conn.cursor_obj.closed and conn.closed


def _columns_rows(tables=None):
    """INFORMATION_SCHEMA.COLUMNS-shaped rows: two columns per table, NULLs where SQL Server reports them."""
    return [(t, name, pos, dtype, length, prec, scale, None, "YES")
            for t in (tables or pm.COLUMNS_TABLES) for pos, name, dtype, length, prec, scale in (
                (1, f"{t}Id", "int", None, 10, 0), (2, "Note", "varchar", 60, None, None))]


def _reference_responder(sql, params):
    if "INFORMATION_SCHEMA" in sql:
        return pm.COLUMNS_HEADER, _columns_rows()
    return ("Id", "Description"), [(1, "Obsolete"), (2, "Active")]


def test_extract_reference_writes_whole_tables(tmp_path):
    src, conn = _source(_reference_responder)
    counts = src.extract_reference(tmp_path)
    assert counts == {**{t: 2 for t in pm.PM_REFERENCE}, "_columns": 2 * len(pm.COLUMNS_TABLES)}
    for sql, params in conn.cursor_obj.calls:
        assert re.match(r"(SELECT|SET) ", sql)
        assert not params or "INFORMATION_SCHEMA" in sql
    assert _read_gz(tmp_path / "MedLists.csv.gz") == [["Id", "Description"], ["1", "Obsolete"], ["2", "Active"]]


def test_extract_reference_ships_the_source_schema_of_every_shipped_table(tmp_path):
    src, conn = _source(_reference_responder)
    src.extract_reference(tmp_path)
    (sql, params), = [(s, p) for s, p in conn.cursor_obj.calls if "INFORMATION_SCHEMA" in s]
    assert pm.COLUMNS_TABLES == pm.PM_TABLES + pm.PM_REFERENCE
    assert tuple(params) == pm.COLUMNS_TABLES and sql.count(pm.PARAM_MARKER) == len(pm.COLUMNS_TABLES)
    assert not any(f"'{t}'" in sql for t in pm.COLUMNS_TABLES)  # table names only bound, never in the text
    rows = _read_gz(tmp_path / "_columns.csv.gz")
    assert rows[0] == list(pm.COLUMNS_HEADER) == [
        "TABLE_NAME", "COLUMN_NAME", "ORDINAL_POSITION", "DATA_TYPE", "CHARACTER_MAXIMUM_LENGTH", "NUMERIC_PRECISION",
        "NUMERIC_SCALE", "DATETIME_PRECISION", "IS_NULLABLE"]
    assert rows[1] == ["PatientProfile", "PatientProfileId", "1", "int", r"\N", "10", "0", r"\N", "YES"]
    assert rows[2] == ["PatientProfile", "Note", "2", "varchar", "60", r"\N", r"\N", r"\N", "YES"]


def test_extract_reference_fails_when_a_shipped_table_has_no_columns_visible(tmp_path):
    def respond(sql, params):
        if "INFORMATION_SCHEMA" in sql:  # no SELECT permission on Language: INFORMATION_SCHEMA hides it
            return pm.COLUMNS_HEADER, _columns_rows(tuple(t for t in pm.COLUMNS_TABLES if t != "Language"))
        return _reference_responder(sql, params)

    src, _ = _source(respond)
    with pytest.raises(PmSourceError) as info:
        src.extract_reference(tmp_path)
    assert info.value.code == "PM_COLUMNS_INCOMPLETE" and info.value.table == "Language"
    assert not (tmp_path / "_columns.csv.gz").exists() and not list(tmp_path.glob("*.part"))


def test_columns_statement_is_a_plain_select_on_information_schema():
    sql = pm.columns_sql()
    assert sql.startswith("SELECT ") and "%" not in sql.replace(pm.PARAM_MARKER, "")
    assert not re.search(r"(?i)\b(INSERT|UPDATE|DELETE|CREATE|INTO|EXEC)\b|#|;|--", sql)
    assert "FROM [INFORMATION_SCHEMA].[COLUMNS] c" in sql and "c.[TABLE_SCHEMA] = 'dbo'" in sql
    assert sql.endswith("ORDER BY c.[TABLE_NAME], c.[ORDINAL_POSITION]")


# ---------- list_patients ----------

def test_list_patients_returns_every_patient_with_inclusion_flag():
    rows = [(1, "P1", 1), (2, "P2", 0), (3, None, 1)]
    src, conn = _source(lambda sql, params: (("PatientProfileId", "PatientId", "Included"), rows))
    assert src.list_patients() == [PatientRef(1, "P1", True), PatientRef(2, "P2", False), PatientRef(3, None, True)]
    sql = conn.cursor_obj.calls[-1][0]
    assert "LIKE 'Obsolete%'" in sql and "ISNULL(p.[pstatus], 'A') = 'O'" in sql and "WHERE" not in sql


# ---------- snapshot ----------

def test_snapshot_writes_pk_owner_and_hash_of_table_columns_only(tmp_path):
    def respond(sql, params):
        table = _table(sql)
        return (("OwnedRowId", "OwnerPatientProfileId", pm.PRIMARY_KEY[table], "Note"),
                [(1, 5, 1, "x"), (1, 6, 1, "x"), (2, 5, 2, None)])

    src, conn = _source(respond)
    counts = src.snapshot(tmp_path)
    assert counts == {t: 3 for t in pm.PM_TABLES}
    rows = _read_gz(tmp_path / "Guarantor.snapshot.csv.gz")
    assert rows == [["pk", "patient_profile_id", "row_hash"], ["1", "5", row_fingerprint((1, "x"))],
                    ["1", "6", row_fingerprint((1, "x"))], ["2", "5", row_fingerprint((2, None))]]
    for sql, params in conn.cursor_obj.calls:
        assert re.match(r"(SELECT|SET) ", sql) and not params
        assert "HASHBYTES" not in sql and "CONCAT_WS" not in sql


def test_snapshot_selects_key_and_owner_explicitly_first():
    for table in pm.PM_TABLES:
        assert pm.snapshot_sql(table).startswith("SELECT o.[OwnedRowId], o.[OwnerPatientProfileId], t.*\n"), table


def test_snapshot_and_extract_do_not_depend_on_reported_pk_casing(tmp_path, monkeypatch):
    """Case-insensitive PM collation: [PatientVisitProcsId] in SQL matches a column the server reports as ...ID."""
    def snap(sql, params):
        return ("OwnedRowId", "OwnerPatientProfileId", pm.PRIMARY_KEY[_table(sql)].upper(), "Note"), [(1, 5, 1, "x")]

    src, _ = _source(snap)
    assert src.snapshot(tmp_path / "s") == {t: 1 for t in pm.PM_TABLES}
    assert _read_gz(tmp_path / "s" / "PatientVisitProcs.snapshot.csv.gz")[1] == ["1", "5", row_fingerprint((1, "x"))]

    monkeypatch.setattr(pm, "IDS_PER_STATEMENT", 1)

    def ext(sql, params):
        return (pm.PRIMARY_KEY[_table(sql)].lower(), "Note"), [(7, "shared")]

    src, _ = _source(ext)
    counts = src.extract([1, 2], tmp_path / "e")
    assert all(counts[t] == 1 for t in pm.SHARED_TABLES)
    assert _read_gz(tmp_path / "e" / "Guarantor.csv.gz") == [["guarantorid", "Note"], ["7", "shared"]]


def test_extract_and_reference_statements_order_by_primary_key():
    for table in pm.PM_TABLES:
        assert pm.extract_template(table).endswith(f"\n ORDER BY t.[{pm.PRIMARY_KEY[table]}]"), table
    for table in pm.PM_REFERENCE:
        assert pm.reference_sql(table) == f"SELECT t.* FROM [dbo].[{table}] t ORDER BY t.[{pm.REFERENCE_KEY[table]}]"


def test_snapshot_refuses_rows_out_of_pk_order(tmp_path):
    src, _ = _source(lambda sql, params: (("OwnedRowId", "OwnerPatientProfileId"), [(2, 1), (1, 1)]))
    with pytest.raises(PmSourceError, match="PM_SNAPSHOT_UNSORTED"):
        src.snapshot(tmp_path)
    assert not list(tmp_path.iterdir())


# ---------- row_fingerprint ----------

def test_row_fingerprint_is_sha256_hex_and_deterministic():
    values = (1, "a", None, Decimal("1.50"), dt.datetime(1970, 1, 15, 8, 30), b"\x01", True, 1.5, dt.date(1970, 1, 15),
              dt.time(8, 30), uuid.UUID(int=1))
    assert re.fullmatch(r"[0-9a-f]{64}", row_fingerprint(values))
    assert row_fingerprint(values) == row_fingerprint(list(values))


@pytest.mark.parametrize("a,b", [
    ((None,), ("",)),
    ((1,), ("1",)),
    ((True,), (1,)),
    ((1.0,), (1,)),
    (("a|b", "c"), ("a", "b|c")),
    (('a","b',), ("a", "b")),
    (("ab", ""), ("a", "b")),
    ((dt.date(1970, 1, 15),), (dt.datetime(1970, 1, 15),)),
    ((b"1",), ("31",)),
    ((Decimal("1"),), (1,)),
    (("x", None), ("x",)),
])
def test_row_fingerprint_distinguishes(a, b):
    assert row_fingerprint(a) != row_fingerprint(b)


def test_row_fingerprint_changes_when_any_column_changes():
    base = [1, "TESTPATIENT", dt.datetime(1970, 1, 15), Decimal("2.00"), None, b"\x00"]
    changed = [2, "TESTPATIENX", dt.datetime(1970, 1, 16), Decimal("2.01"), "", b"\x01"]
    for i, value in enumerate(changed):
        row = list(base)
        row[i] = value
        assert row_fingerprint(row) != row_fingerprint(base), i


def test_row_fingerprint_unknown_type_names_type_only():
    class Opaque:
        def __repr__(self):
            return SECRET

    with pytest.raises(TypeError) as info:
        row_fingerprint([Opaque()])
    assert "Opaque" in str(info.value) and SECRET not in str(info.value)


# ---------- assert_read_only ----------

def _perm_rows(**override):
    return [(k, override.get(k, 0)) for k in pm.PERM_KEYS]


def _perm_source(rows):
    return _source(lambda sql, params: (("k", "v"), rows))


def test_read_only_login_passes_and_query_covers_database_and_every_table():
    src, conn = _perm_source(_perm_rows())
    src.assert_read_only()
    sql = conn.cursor_obj.calls[-1][0]
    assert sql.startswith("SELECT ")
    for perm in pm.WRITE_PERMS:
        assert f"HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', '{perm}')" in sql
        for table in pm.PM_TABLES:
            assert f"HAS_PERMS_BY_NAME('dbo.{table}', 'OBJECT', '{perm}')" in sql
    assert conn.cursor_obj.closed and conn.closed


@pytest.mark.parametrize("key", ["INSERT", "dbo.PatientVisitProcs:DELETE", "dbo.Guarantor:UPDATE"])
def test_write_permission_detected(key):
    src, _ = _perm_source(_perm_rows(**{key: 1}))
    with pytest.raises(PermissionError, match="^PM_WRITE_PERMISSION$"):
        src.assert_read_only()


@pytest.mark.parametrize("rows", [
    [],
    _perm_rows()[:-1],
    _perm_rows(**{"dbo.PatientRace:INSERT": None}),
    _perm_rows() + [("INSERT", 0)],
    _perm_rows() + [("dbo.Other:INSERT", 0)],
])
def test_missing_or_null_permission_answers_fail_closed(rows):
    src, _ = _perm_source(rows)
    with pytest.raises(PermissionError, match="^PM_PERMISSION_UNVERIFIED$"):
        src.assert_read_only()


@pytest.mark.parametrize("value", [True, 2, "0", 0.0])
def test_any_answer_other_than_integer_zero_is_write_permission(value):
    src, _ = _perm_source(_perm_rows(**{"DELETE": value}))
    with pytest.raises(PermissionError, match="^PM_WRITE_PERMISSION$"):
        src.assert_read_only()


# ---------- generated SQL ----------

def test_patient_key_and_primary_key_cover_every_pm_table():
    assert set(pm.PATIENT_KEY) == set(pm.PRIMARY_KEY) == set(pm.PM_TABLES)
    assert pm.SHARED_TABLES <= set(pm.PM_TABLES)


def test_generated_statements_are_plain_selects_with_bracketed_identifiers():
    for table in pm.PM_TABLES:
        for sql in (pm.extract_template(table), pm.snapshot_sql(table)):
            assert sql.startswith("SELECT ") and "%" not in sql, table
            assert not re.search(r"(?i)\b(INSERT|UPDATE|DELETE|CREATE|INTO|EXEC)\b|#|;|--", sql), table
            assert f"FROM [dbo].[{table}] t" in sql
        assert pm.extract_template(table).count("{ids}") == 1
    for table in pm.PM_REFERENCE:
        assert pm.reference_sql(table).startswith(f"SELECT t.* FROM [dbo].[{table}] t ORDER BY ")


def test_identifiers_must_be_plain():
    with pytest.raises(ValueError):
        pm.quote("Patient]; DROP TABLE x--")


def test_generated_pm_sql_files_are_in_sync():
    files = build_pm_sql.outputs()
    assert sorted(p.stem for p in files) == sorted([*pm.PM_TABLES, "_columns"])
    for path, text in files.items():
        assert path.exists() and path.read_text(encoding="utf-8") == text, f"{path.name} stale - run build_pm_sql.py"
        assert max(len(line) for line in text.splitlines()) <= 130, path.name
    assert build_pm_sql.main(["--check"]) == 0


def test_generator_check_fails_on_drift(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(build_pm_sql, "OUT_DIR", tmp_path)
    assert build_pm_sql.main([]) == 0
    assert build_pm_sql.main(["--check"]) == 0
    (tmp_path / "Guarantor.sql").write_text("-- edited\n", encoding="utf-8")
    (tmp_path / "Old.sql").write_text("", encoding="utf-8")
    assert build_pm_sql.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert "Guarantor.sql" in out and "Old.sql" in out


def test_csv_text_is_utf8(tmp_path):
    def respond(sql, params):
        return _reference_responder(sql, params) if "INFORMATION_SCHEMA" in sql else (("Id", "Name"), [(1, "Zoë")])

    src, _ = _source(respond)
    src.extract_reference(tmp_path)
    assert gzip.decompress((tmp_path / "Language.csv.gz").read_bytes()).endswith("Zoë\n".encode("utf-8"))


# ---------- report: one signed-pack query (2.4.0) ----------

REPORT_SQL = "SELECT c.name AS column_name, COUNT(*) AS n FROM sys.columns c GROUP BY c.name"


def test_report_streams_a_gzip_csv_after_the_session_settings(tmp_path):
    source, conn = _source(lambda sql, params: (("column_name", "n"), [("Attachment", 1), ("Description", None)]))
    out = tmp_path / "report.csv.gz"
    assert source.report(REPORT_SQL, out, 10) == 2
    assert _read_gz(out) == [["column_name", "n"], ["Attachment", "1"], ["Description", "\\N"]]
    calls = conn.cursor_obj.calls
    assert [c[0] for c in calls[:3]] == list(pm.SESSION_SQL) and calls[3] == (REPORT_SQL, None)
    assert conn.closed and conn.cursor_obj.closed


def test_report_refuses_identifying_columns_before_any_row(tmp_path):
    source, _ = _source(lambda sql, params: (("PatientProfileId", "n"), [(1, SECRET)]))
    out = tmp_path / "report.csv.gz"
    with pytest.raises(PmSourceError) as err:
        source.report(REPORT_SQL, out, 10)
    assert err.value.code == "REPORT_IDENTIFIES_PATIENTS" and not out.exists()
    assert not list(tmp_path.iterdir())


def test_report_refuses_more_rows_than_allowed(tmp_path):
    source, _ = _source(lambda sql, params: (("n",), [(i,) for i in range(3)]))
    with pytest.raises(PmSourceError) as err:
        source.report(REPORT_SQL, tmp_path / "report.csv.gz", 2)
    assert err.value.code == "REPORT_TOO_MANY_ROWS" and not list(tmp_path.iterdir())


def test_report_database_fault_hides_driver_text(tmp_path):
    def boom(sql, params):
        raise RuntimeError(f"driver says {SECRET}")
    source, _ = _source(boom)
    with pytest.raises(PmSourceError) as err:
        source.report(REPORT_SQL, tmp_path / "report.csv.gz", 10)
    assert err.value.code == "PM_REPORT_FAILED" and SECRET not in str(err.value) and not list(tmp_path.iterdir())


# ---------- PM attached files (mapping sheet #8: move the files held in the PM database, as they are) ----------

def _files_responder(rows, blobs):
    def answer(sql, params):
        if sql.startswith("SET "):
            return None, []
        if "DATALENGTH" in sql:
            assert set(params) <= {"P1", "P2", "P3"}
            return [c for c in pm.PM_FILE_COLUMNS], [r for r in rows if r[1] in params]
        if sql == pm.PM_FILE_DATA_SQL:
            return ("Data",), [(blobs[params[0]],)]
        raise AssertionError(sql)
    return answer


FILE_ROWS = [
    (11, "P1", "Doe", "Jo", "", "F", dt.datetime(1980, 2, 2), "scan.tif", "Scan", dt.datetime(2015, 3, 4, 9, 5), 4, 1),
    (12, "P1", "Doe", "Jo", "", "F", dt.datetime(1980, 2, 2), "big.pdf", "Scan", dt.datetime(2016, 1, 1, 0, 0), 999, 1),
    (13, "P2", "Roe", "Al", "B", "M", None, "note.msg", None, None, 0, 0),
]


def test_files_lists_the_patients_files_then_reads_each_file_in_one_session():
    source, conn = _source(_files_responder(FILE_ROWS, {11: b"II*\x00"}))
    got = list(source.iter_files(["P1", "P2"], max_bytes=100))
    assert [(f.attachment_id, f.patient_id, f.name, data) for f, data in got] == [
        (11, "P1", "scan.tif", b"II*\x00"), (12, "P1", "big.pdf", None), (13, "P2", "note.msg", None)]
    first = got[0][0]
    assert (first.dob, first.created, first.bytes, first.included) == ("02/02/1980", "03/04/2015 09:05", 4, True)
    assert got[2][0].included is False and got[2][0].dob == "" and got[2][0].created == ""
    sqls = [c[0] for c in conn.cursor_obj.calls]
    assert sqls[:len(pm.SESSION_SQL)] == list(pm.SESSION_SQL) and pm.TEXTSIZE_SQL in sqls
    assert sqls.count(pm.PM_FILE_DATA_SQL) == 1                    # too big (12) and empty (13) are never read
    assert conn.closed


def test_files_sql_binds_the_ids_and_never_writes_them_into_the_text():
    sql = pm.pm_files_sql(3)
    assert sql.count(pm.PARAM_MARKER) == 3 and "%" not in sql.replace(pm.PARAM_MARKER, "")
    assert "[dbo].[PatientProfileAttachment]" in sql
    assert "[Data]" not in sql.split("FROM")[0].replace("DATALENGTH(a.[Data])", "")     # sized, never read in the list


def test_files_database_fault_hides_driver_text():
    def boom(sql, params):
        if sql.startswith("SET "):
            return None, []
        raise RuntimeError(f"driver says {SECRET}")
    source, _ = _source(boom)
    with pytest.raises(PmSourceError) as err:
        list(source.iter_files(["P1"], max_bytes=100))
    assert err.value.code == "PM_FILES_FAILED" and SECRET not in str(err.value)


# ---------- extract_query: one signed patient-level extract (run_extract, 3.0.0) ----------

def test_extract_query_writes_every_row_with_null_as_empty_and_patient_columns_allowed(tmp_path):
    rows = [(SECRET, None, 7), ("Doe", "", Decimal("1.5"))]
    source, conn = _source(lambda sql, params: (("Last Name", "Notes", "n"), rows))
    out = tmp_path / "extract.csv.gz"
    assert source.extract_query(REPORT_SQL, out, 10) == 2
    assert _read_gz(out) == [["Last Name", "Notes", "n"], [SECRET, "", "7"], ["Doe", "", "1.5"]]
    assert [c[0] for c in conn.cursor_obj.calls[:3]] == list(pm.SESSION_SQL)


def test_extract_query_refuses_more_rows_than_allowed_and_leaves_no_file(tmp_path):
    source, _ = _source(lambda sql, params: (("n",), [(i,) for i in range(3)]))
    with pytest.raises(PmSourceError) as err:
        source.extract_query(REPORT_SQL, tmp_path / "extract.csv.gz", 2)
    assert err.value.code == "EXTRACT_TOO_MANY_ROWS" and not list(tmp_path.iterdir())


def test_extract_query_fault_hides_driver_text(tmp_path):
    def boom(sql, params):
        raise RuntimeError(f"driver says {SECRET}")
    source, _ = _source(boom)
    with pytest.raises(PmSourceError) as err:
        source.extract_query(REPORT_SQL, tmp_path / "extract.csv.gz", 10)
    assert err.value.code == "PM_EXTRACT_QUERY_FAILED" and SECRET not in str(err.value)


def test_a_patient_level_report_may_carry_identifying_columns(tmp_path):
    source, _ = _source(lambda sql, params: (("PatientProfileId", "n"), [(1, 2)]))
    out = tmp_path / "report.csv.gz"
    assert source.report(REPORT_SQL, out, 10, patient_level=True) == 1
    assert _read_gz(out) == [["PatientProfileId", "n"], ["1", "2"]]
