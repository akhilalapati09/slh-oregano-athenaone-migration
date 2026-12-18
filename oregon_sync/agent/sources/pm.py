"""Reads the client's practice-management database (athenaPractice, SQL Server) strictly read-only into local gzip CSV files:
the patient list, the rows of a batch of patients from the 12 patient-owned tables, whole reference tables plus the source
schema (INFORMATION_SCHEMA.COLUMNS) of all 17 shipped tables, and per-table row-fingerprint snapshots for change detection.
Nothing is created or changed on the source: the only statements sent are the three SET session options and plain SELECTs;
patient ids (at most 1,000 per statement) and table names travel only as bind parameters.

    source = PmSource(connect)
    source.assert_read_only()                      # PermissionError("PM_WRITE_PERMISSION" | "PM_PERMISSION_UNVERIFIED")
    refs = source.list_patients()                  # [PatientRef(patient_profile_id, patient_id, included), ...]
    source.extract([r.patient_profile_id for r in refs[:500]], Path("out/batch1"))   # <Table>.csv.gz -> {table: rows}
    source.extract_reference(Path("out/reference"))   # <Table>.csv.gz + _columns.csv.gz -> {table | "_columns": rows}
    source.snapshot(Path("out/snapshot"))          # <Table>.snapshot.csv.gz: pk, patient_profile_id, row_hash

connect contract: a zero-argument callable returning an open DB-API 2.0 connection (python-tds in production, '%s'
markers, see PARAM_MARKER) created with login timeout LOGIN_TIMEOUT_S and query timeout QUERY_TIMEOUT_S, e.g.
    lambda: pytds.connect(dsn=host, database=db, user=u, password=pw, login_timeout=LOGIN_TIMEOUT_S, timeout=QUERY_TIMEOUT_S)
One connection per public call, closed when the call returns. The generated statements are rendered for review to
oregon_sync/agent/sql/pm/<Table>.sql by oregon_sync/agent/sql/build_pm_sql.py (a test keeps them in sync).
Errors carry a code, the table and the exception class name only (PmSourceError, original chained): never row values or a
driver message, which can quote data. Files are written to <name>.part and renamed when complete, so a failed call leaves
no partial file and a re-run simply overwrites. CSV text (csv_value): SQL NULL is written as \\N and an empty string as
an empty field, so the two stay apart; a text value starting with a backslash gets one more backslash in front. Every
statement has an ORDER BY on the primary key (extract chunks follow the sorted ids), so unchanged data gives
byte-identical files."""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from oregon_sync.common import query_pack

PM_TABLES = ("PatientProfile", "PatientRace", "PatientEthnicity", "Guarantor", "Employer", "PatientContacts",
             "PatientRelationship", "PatientInsurance", "Appointments", "PatientVisit", "PatientVisitDiags", "PatientVisitProcs")
PM_REFERENCE = ("DoctorFacility", "MedLists", "InsuranceCarriers", "ApptType", "Language")
PRIMARY_KEY = {
    "PatientProfile": "PatientProfileId", "PatientRace": "PatientRaceId", "PatientEthnicity": "PatientEthnicityId",
    "Guarantor": "GuarantorId", "Employer": "EmployerId", "PatientContacts": "PatientContactsId",
    "PatientRelationship": "PatientRelationshipId", "PatientInsurance": "PatientInsuranceId",
    "Appointments": "AppointmentsId", "PatientVisit": "PatientVisitId", "PatientVisitDiags": "PatientVisitDiagsId",
    "PatientVisitProcs": "PatientVisitProcsId",
}
REFERENCE_KEY = {  # athenaPractice 25.0 data dictionary; used only to give reference files a stable row order
    "DoctorFacility": "DoctorFacilityId", "MedLists": "MedListsId", "InsuranceCarriers": "InsuranceCarriersId",
    "ApptType": "ApptTypeId", "Language": "LanguageId",
}
# How each table reaches PatientProfileId: a SELECT of (primary key of the table's row, owning PatientProfileId) pairs,
# unique per pair. Guarantor, Employer and PatientContacts rows can belong to several patients (SHARED_TABLES).
PATIENT_KEY = {
    "PatientProfile": "SELECT [PatientProfileId], [PatientProfileId] FROM [dbo].[PatientProfile]",
    "PatientRace": "SELECT [PatientRaceId], [PatientProfileId] FROM [dbo].[PatientRace]",
    "PatientEthnicity": "SELECT [PatientEthnicityId], [PatientProfileId] FROM [dbo].[PatientEthnicity]",
    "Guarantor": "SELECT [GuarantorId], [PatientProfileId] FROM [dbo].[PatientProfile] WHERE [GuarantorId] IS NOT NULL",
    "Employer": "SELECT [EmployerId], [PatientProfileId] FROM [dbo].[PatientProfile] WHERE [EmployerId] IS NOT NULL\n"
                "UNION\n"  # the guarantor's employer too: the ETL reads it (guarantor_employer_name)
                "SELECT g.[EmployerId], p.[PatientProfileId] FROM [dbo].[PatientProfile] p\n"
                "  JOIN [dbo].[Guarantor] g ON g.[GuarantorId] = p.[GuarantorId] WHERE g.[EmployerId] IS NOT NULL",
    "PatientContacts": "SELECT DISTINCT [RelatedPartyId], [PatientProfileId] FROM [dbo].[PatientRelationship]\n"
                       " WHERE [Type] = 5 AND [RelatedPartyId] IS NOT NULL",  # Type 5 = personal contact
    "PatientRelationship": "SELECT [PatientRelationshipId], [PatientProfileId] FROM [dbo].[PatientRelationship]",
    "PatientInsurance": "SELECT [PatientInsuranceId], [PatientProfileId] FROM [dbo].[PatientInsurance]",
    "Appointments": "SELECT [AppointmentsId], [OwnerId] FROM [dbo].[Appointments] WHERE [ApptKind] = 1",  # 1 = patient
    "PatientVisit": "SELECT [PatientVisitId], [PatientProfileId] FROM [dbo].[PatientVisit]",
    "PatientVisitDiags": "SELECT d.[PatientVisitDiagsId], v.[PatientProfileId] FROM [dbo].[PatientVisitDiags] d\n"
                         "  JOIN [dbo].[PatientVisit] v ON v.[PatientVisitId] = d.[PatientVisitId]",
    "PatientVisitProcs": "SELECT r.[PatientVisitProcsId], v.[PatientProfileId] FROM [dbo].[PatientVisitProcs] r\n"
                         "  JOIN [dbo].[PatientVisit] v ON v.[PatientVisitId] = r.[PatientVisitId]",
}
SHARED_TABLES = frozenset({"Guarantor", "Employer", "PatientContacts"})
# The source schema of every shipped table travels with the reference files (_columns.csv.gz), so the staging database
# on our box is created with the same columns and types (oregon_sync/controller/stage_schema.py).
COLUMNS_TABLES = PM_TABLES + PM_REFERENCE
COLUMNS_FILE = "_columns"
COLUMNS_HEADER = ("TABLE_NAME", "COLUMN_NAME", "ORDINAL_POSITION", "DATA_TYPE", "CHARACTER_MAXIMUM_LENGTH",
                  "NUMERIC_PRECISION", "NUMERIC_SCALE", "DATETIME_PRECISION", "IS_NULLABLE")

LOGIN_TIMEOUT_S = 15
QUERY_TIMEOUT_S = 3600
LOCK_TIMEOUT_MS = 30000
SESSION_SQL = ("SET TRANSACTION ISOLATION LEVEL READ COMMITTED", f"SET LOCK_TIMEOUT {LOCK_TIMEOUT_MS}", "SET NOCOUNT ON")
PARAM_MARKER = "%s"  # python-tds; parameterised statements therefore must not contain a literal '%'
IDS_PER_STATEMENT = 1000  # SQL Server allows 2,100 parameters per statement
FETCH_ROWS = 5000
WRITE_PERMS = ("INSERT", "UPDATE", "DELETE")
SNAPSHOT_HEADER = ("pk", "patient_profile_id", "row_hash")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
OWNER_COLUMNS = "o ([OwnedRowId], [OwnerPatientProfileId])"
NULL_TEXT = r"\N"  # SQL NULL in extract files (csv_value)

# Executed without parameters, so the literal '%' is safe. Rule as etl/sql/30_xform_patient.sql include_flag.
LIST_PATIENTS_SQL = """SELECT p.[PatientProfileId], p.[PatientId],
       CASE WHEN ISNULL(s.[Description], '') LIKE 'Obsolete%' OR ISNULL(p.[pstatus], 'A') = 'O' THEN 0 ELSE 1 END
  FROM [dbo].[PatientProfile] p
  LEFT JOIN [dbo].[MedLists] s ON s.[MedListsId] = p.[PatientStatusMId]
 ORDER BY p.[PatientProfileId]"""
PERM_KEYS = WRITE_PERMS + tuple(f"dbo.{t}:{p}" for t in PM_TABLES for p in WRITE_PERMS)
# Database scope plus every table: a grant on the dbo schema or on one table is missed by the database-scope answer.
PERM_SQL = "\nUNION ALL ".join(
    [f"SELECT '{p}', HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', '{p}')" for p in WRITE_PERMS]
    + [f"SELECT 'dbo.{t}:{p}', HAS_PERMS_BY_NAME('dbo.{t}', 'OBJECT', '{p}')" for t in PM_TABLES for p in WRITE_PERMS])


# PM attached files (client mapping sheet #8, 12/04: "move files currently held in the athenaPractice (PM) database"):
# dbo.PatientProfileAttachment, the file in the image column Data. Listed without Data, then read one file at a time.
# Included = the PM patient rule (LIST_PATIENTS_SQL) written without a literal '%' (parameterised statement).
PM_FILE_COLUMNS = ("PatientProfileAttachmentId", "PatientId", "Last", "First", "Middle", "Sex", "Birthdate", "Name",
                   "Type", "Created", "bytes", "included")
PM_FILES_TEMPLATE = """SELECT a.[PatientProfileAttachmentId], p.[PatientId], p.[Last], p.[First], p.[Middle], p.[Sex],
       p.[Birthdate], a.[Name], a.[Type], a.[Created], CAST(ISNULL(DATALENGTH(a.[Data]), 0) AS BIGINT) AS bytes,
       CASE WHEN LEFT(ISNULL(s.[Description], ''), 8) = 'Obsolete' OR ISNULL(p.[pstatus], 'A') = 'O' THEN 0 ELSE 1 END
  FROM [dbo].[PatientProfileAttachment] a
  JOIN [dbo].[PatientProfile] p ON p.[PatientProfileId] = a.[PatientProfileId]
  LEFT JOIN [dbo].[MedLists] s  ON s.[MedListsId] = p.[PatientStatusMId]
 WHERE p.[PatientId] IN ({ids})
 ORDER BY p.[PatientId], a.[PatientProfileAttachmentId]"""
PM_FILE_DATA_SQL = "SELECT a.[Data] FROM [dbo].[PatientProfileAttachment] a WHERE a.[PatientProfileAttachmentId] = %s"
TEXTSIZE_SQL = "SET TEXTSIZE 2147483647"   # the driver's default text size can cut an image column short


def pm_files_sql(n_ids: int) -> str:
    return PM_FILES_TEMPLATE.replace("{ids}", ", ".join([PARAM_MARKER] * n_ids))


def _us_date(value: Any, with_time: bool = False) -> str:
    if not isinstance(value, (dt.date, dt.datetime)):
        return ""
    return value.strftime("%m/%d/%Y %H:%M" if with_time else "%m/%d/%Y")


@dataclass(frozen=True)
class PmFile:
    """One PM attached file, without its bytes. PHI (names, DOB, file name): S3 metadata only, never logged or sent."""
    attachment_id: int
    patient_id: str
    last: str
    first: str
    middle: str
    sex: str
    dob: str          # MM/DD/YYYY or ''
    name: str
    type: str
    created: str      # MM/DD/YYYY HH:MM or ''
    bytes: int
    included: bool    # PM patient rule (False = obsolete chart)


def _pm_file(row: Sequence[Any]) -> PmFile:
    aid, pid, last, first, middle, sex, dob, name, ftype, created, size, flag = row
    text = lambda v: "" if v is None else str(v).strip()
    return PmFile(int(aid), text(pid), text(last), text(first), text(middle), text(sex), _us_date(dob), text(name),
                  text(ftype), _us_date(created, with_time=True), int(size or 0), flag == 1)


@dataclass(frozen=True)
class PatientRef:
    patient_profile_id: int
    patient_id: str | None  # PM PatientId, the legacy id the EHR links to; NULL in PM stays None
    included: bool          # inclusion rule of etl/sql/30_xform_patient.sql (False = obsolete chart)


class PmSourceError(RuntimeError):
    def __init__(self, code: str, table: str, error: str = ""):
        super().__init__(f"{code} table={table}" + (f" error={error}" if error else ""))
        self.code = code
        self.table = table
        self.error = error


# ---------- pure helpers (unit tested) ----------

def quote(name: str) -> str:
    if not IDENTIFIER.fullmatch(name):
        raise ValueError("not a plain identifier")
    return f"[{name}]"


def _indent(sql: str, pad: str) -> str:
    return sql.replace("\n", "\n" + pad)


def extract_template(table: str) -> str:
    """All columns of the table's rows owned by the patients bound at {ids} (replaced by one marker per id)."""
    pk = quote(PRIMARY_KEY[table])
    return (f"SELECT t.*\n  FROM [dbo].{quote(table)} t\n WHERE t.{pk} IN (\n"
            f"       SELECT o.[OwnedRowId]\n         FROM ({_indent(PATIENT_KEY[table], ' ' * 15)}\n"
            f"              ) AS {OWNER_COLUMNS}\n"
            "        WHERE o.[OwnerPatientProfileId] IN ({ids}))\n"
            f" ORDER BY t.{pk}")


def extract_sql(table: str, n_ids: int) -> str:
    return extract_template(table).replace("{ids}", ", ".join([PARAM_MARKER] * n_ids))


def snapshot_sql(table: str) -> str:
    """Row key and owning patient first (by position, so the server's reported column casing never matters), then every
    column of the table; one row per (row, owner), ordered by (pk, owner)."""
    pk = quote(PRIMARY_KEY[table])
    return (f"SELECT o.[OwnedRowId], o.[OwnerPatientProfileId], t.*\n  FROM [dbo].{quote(table)} t\n"
            f"  JOIN ({_indent(PATIENT_KEY[table], ' ' * 8)}\n       ) AS {OWNER_COLUMNS}\n    ON o.[OwnedRowId] = t.{pk}\n"
            f" WHERE o.[OwnerPatientProfileId] IS NOT NULL\n ORDER BY t.{pk}, o.[OwnerPatientProfileId]")


def reference_sql(table: str) -> str:
    return f"SELECT t.* FROM [dbo].{quote(table)} t ORDER BY t.{quote(REFERENCE_KEY[table])}"


def columns_template() -> str:
    """The source schema of the shipped tables, whose names are bound at {tables} (one marker per name)."""
    cols = [f"c.{quote(n)}" for n in COLUMNS_HEADER]
    return (f"SELECT {', '.join(cols[:5])},\n       {', '.join(cols[5:])}\n  FROM [INFORMATION_SCHEMA].[COLUMNS] c\n"
            " WHERE c.[TABLE_SCHEMA] = 'dbo' AND c.[TABLE_NAME] IN ({tables})\n"
            " ORDER BY c.[TABLE_NAME], c.[ORDINAL_POSITION]")


def columns_sql() -> str:
    return columns_template().replace("{tables}", ", ".join([PARAM_MARKER] * len(COLUMNS_TABLES)))


# Ordered: bool before int and datetime before date (subclasses). The tag keeps 1, '1', True, 1.0 and Decimal 1 apart.
_ENCODERS: tuple[tuple[type | tuple[type, ...], str, Callable[[Any], str]], ...] = (
    (bool, "b", lambda v: "1" if v else "0"),
    (int, "i", str),
    (str, "s", lambda v: v),
    (Decimal, "d", lambda v: format(v, "f")),  # plain digits: str() would give '0E-8'
    (float, "f", repr),
    (dt.datetime, "dt", lambda v: v.isoformat()),
    (dt.date, "da", lambda v: v.isoformat()),
    (dt.time, "t", lambda v: v.isoformat()),
    ((bytes, bytearray, memoryview), "x", lambda v: bytes(v).hex()),
    (uuid.UUID, "u", str),
)


def _typed(value: Any) -> tuple[str, str]:
    for kind, tag, encode in _ENCODERS:
        if isinstance(value, kind):
            return tag, encode(value)
    raise TypeError(f"unsupported column value type: {type(value).__name__}")


def csv_value(value: Any) -> str:
    """Text written to extract files: NULL as the sentinel NULL_TEXT (\\N), '' as an empty field, a text value starting
    with a backslash with one more in front (so it never reads as the sentinel), datetimes ISO-8601, bytes as hex, bit as
    1/0. The staging loader decodes it (oregon_sync/controller/stage_schema.convert_expr)."""
    if value is None:
        return NULL_TEXT
    tag, text = _typed(value)
    return "\\" + text if tag == "s" and text.startswith("\\") else text


def row_fingerprint(values: Iterable[Any]) -> str:
    """SHA-256 hex of the column values in order, each JSON-encoded with a type tag (NULL as null), so NULL vs '',
    1 vs '1' and separators inside values cannot collide."""
    payload = json.dumps([None if v is None else _typed(v) for v in values], separators=(",", ":"))
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def perm_error(rows: Iterable[Any]) -> str | None:
    """None only when every PERM_KEYS key came back exactly once as the integer 0. PM_WRITE_PERMISSION when any answer
    is a value other than integer 0; PM_PERMISSION_UNVERIFIED when answers are missing, NULL, duplicated or unknown."""
    rows = list(rows)
    if not all(isinstance(r, (tuple, list)) and len(r) == 2 for r in rows):
        return "PM_PERMISSION_UNVERIFIED"
    answers = [v for k, v in rows if k in PERM_KEYS]
    if any(v is not None and not (type(v) is int and v == 0) for v in answers):
        return "PM_WRITE_PERMISSION"
    if sorted(k for k, _ in rows) != sorted(PERM_KEYS) or None in answers:
        return "PM_PERMISSION_UNVERIFIED"
    return None


# ---------- I/O ----------

@contextmanager
def _guard(code: str, table: str) -> Iterator[None]:
    """Re-raise anything but our own errors as PmSourceError(code, table, class name), original chained."""
    try:
        yield
    except (PermissionError, PmSourceError):
        raise
    except Exception as exc:
        raise PmSourceError(code, table, type(exc).__name__) from exc


@contextmanager
def _csv_out(path: Path) -> Iterator[Any]:
    """csv writer onto <path>.part (gzip, UTF-8, LF, mtime 0 so equal content gives equal bytes); renamed when complete."""
    part = path.with_name(path.name + ".part")
    try:
        with open(part, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz, \
                io.TextIOWrapper(gz, encoding="utf-8", newline="") as text:
            yield csv.writer(text, lineterminator="\n")
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def _rows(cur: Any) -> Iterator[Sequence[Any]]:
    while batch := cur.fetchmany(FETCH_ROWS):
        yield from batch


def _names(cur: Any) -> list[str]:
    return [d[0] for d in cur.description]


def _position(names: list[str], column: str) -> int:
    """Index of a column ignoring case: PM collations are case-insensitive, so the reported casing may differ."""
    return [n.casefold() for n in names].index(column.casefold())


def _first_per_key(rows: Iterable[Sequence[Any]], key: int, seen: set[Any]) -> Iterator[Sequence[Any]]:
    for row in rows:
        if row[key] not in seen:
            seen.add(row[key])
            yield row


def _write_rows(out: Any, rows: Iterable[Sequence[Any]]) -> int:
    written = 0
    for row in rows:
        out.writerow([csv_value(v) for v in row])
        written += 1
    return written


class PmSource:
    def __init__(self, connect: Callable[[], Any]):
        self._connect = connect

    @contextmanager
    def _session(self) -> Iterator[Any]:
        with closing(self._connect()) as conn, closing(conn.cursor()) as cur:
            for sql in SESSION_SQL:
                cur.execute(sql)
            yield cur

    def assert_read_only(self) -> None:
        with _guard("PM_PERMISSION_CHECK_FAILED", "*"), self._session() as cur:
            cur.execute(PERM_SQL)
            code = perm_error(tuple(r) for r in _rows(cur))
        if code:
            raise PermissionError(code)

    def list_patients(self) -> list[PatientRef]:
        with _guard("PM_LIST_FAILED", "PatientProfile"), self._session() as cur:
            cur.execute(LIST_PATIENTS_SQL)
            return [PatientRef(int(pid), patient_id, flag == 1) for pid, patient_id, flag in _rows(cur)]

    def extract(self, patient_ids: Sequence[int], out_dir: Path) -> dict[str, int]:
        ids = sorted({int(i) for i in patient_ids})
        if not ids:
            raise ValueError("no patient ids")
        out_dir.mkdir(parents=True, exist_ok=True)
        with _guard("PM_EXTRACT_FAILED", "*"), self._session() as cur:
            counts = {}
            for table in PM_TABLES:
                with _guard("PM_EXTRACT_FAILED", table):
                    counts[table] = self._extract_table(cur, table, ids, out_dir / f"{table}.csv.gz")
            return counts

    def extract_reference(self, out_dir: Path) -> dict[str, int]:
        out_dir.mkdir(parents=True, exist_ok=True)
        with _guard("PM_EXTRACT_FAILED", "*"), self._session() as cur:
            counts = {}
            for table in PM_REFERENCE:
                with _guard("PM_EXTRACT_FAILED", table), _csv_out(out_dir / f"{table}.csv.gz") as out:
                    cur.execute(reference_sql(table))
                    out.writerow(_names(cur))
                    counts[table] = _write_rows(out, _rows(cur))
            with _guard("PM_EXTRACT_FAILED", COLUMNS_FILE), _csv_out(out_dir / f"{COLUMNS_FILE}.csv.gz") as out:
                counts[COLUMNS_FILE] = self._write_columns(cur, out)
            return counts

    def snapshot(self, out_dir: Path) -> dict[str, int]:
        out_dir.mkdir(parents=True, exist_ok=True)
        with _guard("PM_SNAPSHOT_FAILED", "*"), self._session() as cur:
            counts = {}
            for table in PM_TABLES:
                with _guard("PM_SNAPSHOT_FAILED", table):
                    counts[table] = self._snapshot_table(cur, table, out_dir / f"{table}.snapshot.csv.gz")
            return counts

    def report(self, sql: str, out_path: Path, max_rows: int, patient_level: bool = False) -> int:
        """One signed-pack PM report query (query_pack source 'pm', already checked read-only) streamed to out_path (gzip
        CSV); returns the row count. As the EHR reports: a column that identifies a patient stops it before any row is
        written (REPORT_IDENTIFIES_PATIENTS), more than max_rows rows stops it (REPORT_TOO_MANY_ROWS); any other fault is
        PM_REPORT_FAILED with the class name only. No partial file is left behind. A patient_level query (3.7.0) skips the
        identifier check only."""
        written = 0
        with _guard("PM_REPORT_FAILED", "report"), self._session() as cur, _csv_out(out_path) as out:
            cur.execute(sql)
            names = _names(cur)
            if not patient_level and query_pack.identifying_columns(names):
                raise PmSourceError("REPORT_IDENTIFIES_PATIENTS", "report")
            out.writerow(names)
            for row in _rows(cur):
                if written >= max_rows:
                    raise PmSourceError("REPORT_TOO_MANY_ROWS", "report")
                out.writerow([csv_value(v) for v in row])
                written += 1
        return written

    def extract_query(self, sql: str, out_path: Path, max_rows: int) -> int:
        """One signed-pack PM EXTRACT query (kind 'extract', already checked read-only): a patient-level athena file streamed
        to out_path (gzip CSV, header + rows, NULL as an empty field). PHI by design - no identifying-column guard, but more
        than max_rows rows stops it (EXTRACT_TOO_MANY_ROWS); any other fault is PM_EXTRACT_QUERY_FAILED with the class name
        only. No partial file is left behind; nothing is logged but the count."""
        written = 0
        with _guard("PM_EXTRACT_QUERY_FAILED", "extract"), self._session() as cur, _csv_out(out_path) as out:
            cur.execute(sql)
            out.writerow(_names(cur))
            for row in _rows(cur):
                if written >= max_rows:
                    raise PmSourceError("EXTRACT_TOO_MANY_ROWS", "extract")
                out.writerow(["" if v is None else v if isinstance(v, str) else _typed(v)[1] for v in row])
                written += 1
        return written

    def iter_files(self, patient_ids: Sequence[str], max_bytes: int) -> Iterator[tuple[PmFile, bytes | None]]:
        """The PM attached files of these patients (PM PatientIds), in one session: (file, its bytes) one at a time; bytes
        None when the file is empty or larger than max_bytes (not read). Any fault -> PM_FILES_FAILED (class name only)."""
        ids = sorted({str(i) for i in patient_ids})
        if not ids:
            raise ValueError("no patient ids")
        with _guard("PM_FILES_FAILED", "PatientProfileAttachment"), self._session() as cur:
            cur.execute(TEXTSIZE_SQL)
            files: list[PmFile] = []
            for i in range(0, len(ids), IDS_PER_STATEMENT):
                chunk = ids[i:i + IDS_PER_STATEMENT]
                cur.execute(pm_files_sql(len(chunk)), tuple(chunk))
                files.extend(_pm_file(r) for r in _rows(cur))
            for f in files:
                if f.bytes == 0 or f.bytes > max_bytes:
                    yield f, None
                    continue
                cur.execute(PM_FILE_DATA_SQL, (f.attachment_id,))
                rows = list(_rows(cur))
                data = rows[0][0] if rows and rows[0][0] is not None else b""
                yield f, bytes(data)

    @staticmethod
    def _extract_table(cur: Any, table: str, ids: list[int], path: Path) -> int:
        """Statements of at most IDS_PER_STATEMENT ids appended to one file; a shared row is written once."""
        seen: set[Any] = set()
        written = 0
        with _csv_out(path) as out:
            for start in range(0, len(ids), IDS_PER_STATEMENT):
                chunk = tuple(ids[start:start + IDS_PER_STATEMENT])
                cur.execute(extract_sql(table, len(chunk)), chunk)
                names = _names(cur)
                if start == 0:
                    out.writerow(names)
                rows = _rows(cur)
                if table in SHARED_TABLES:
                    rows = _first_per_key(rows, _position(names, PRIMARY_KEY[table]), seen)
                written += _write_rows(out, rows)
        return written

    @staticmethod
    def _write_columns(cur: Any, out: Any) -> int:
        """Source schema rows of COLUMNS_TABLES; a table with no visible column (missing, or no SELECT permission:
        INFORMATION_SCHEMA hides it) fails the file, so the staging database is never built from a partial schema."""
        cur.execute(columns_sql(), COLUMNS_TABLES)
        names = _names(cur)
        rows = list(_rows(cur))  # schema rows only: a few thousand at most
        table = _position(names, "TABLE_NAME")
        found = {str(r[table]).casefold() for r in rows}
        missing = [t for t in COLUMNS_TABLES if t.casefold() not in found]
        if missing:
            raise PmSourceError("PM_COLUMNS_INCOMPLETE", missing[0])
        out.writerow(names)
        return _write_rows(out, rows)

    @staticmethod
    def _snapshot_table(cur: Any, table: str, path: Path) -> int:
        cur.execute(snapshot_sql(table))  # columns: row key, owner, then the table's columns
        written, last = 0, None
        with _csv_out(path) as out:
            out.writerow(SNAPSHOT_HEADER)
            for row in _rows(cur):
                order = (row[0], row[1])
                if last is not None and order <= last:  # a later step merge-joins snapshots on this order
                    raise PmSourceError("PM_SNAPSHOT_UNSORTED", table)
                last = order
                out.writerow((csv_value(row[0]), csv_value(row[1]), row_fingerprint(row[2:])))
                written += 1
        return written
