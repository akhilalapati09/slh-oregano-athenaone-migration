"""Staging schema rules for the oregano_stage database on our box: source column -> staging column type, the T-SQL that
creates staging and landing tables, the TRY_CONVERT from landing text to the staging type, the schema-drift rule, the
ownership plan of every shipped PM table (TABLES), the schema round trip on the box and the one-transaction load script
of a batch (load_sql). Pure: text in, text out, no I/O. The same file is shipped to the box and run there by python3
(3.10, stdlib only - a test keeps it so) through the driver in oregon_sync/controller/box.py, because the per-column SQL
of a batch is too large for an SSM command.

    cols = parse_columns(csv_rows)                       # _columns.csv rows (header first) -> {table: [Column, ...]}
    stage_type(cols["PatientVisit"][0])                  # 'int'; datetime -> 'datetime2(6)', text -> 'varchar(max)', ...
    create_table_sql("PatientVisit", cols["PatientVisit"], key="PatientVisitId")   # IF OBJECT_ID(...) IS NULL CREATE ...
    drifted(shipped, existing)                           # tables whose staging columns differ from the shipped schema
    load_sql(BatchFiles(...), source, existing)          # the batch's sqlcmd script: one transaction, '@@' marker lines

Errors are StageSchemaError(code, table, detail): stable code, a table name, a type name - never a value or an identifier
that failed validation (which could be anything). Identifiers written into T-SQL match IDENTIFIER and are bracket-quoted;
run and batch ids match LITERAL; patient ids are ints. Rows never pass through here: only schema rows and CSV headers."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
LITERAL = re.compile(r"[A-Za-z0-9_.-]{1,64}")    # run / batch ids (oregon_sync.common.keys ids), written as N'...'
PATH = re.compile(r"/[A-Za-z0-9_./-]+")
COLUMNS_HEADER = ("TABLE_NAME", "COLUMN_NAME", "ORDINAL_POSITION", "DATA_TYPE", "CHARACTER_MAXIMUM_LENGTH",
                  "NUMERIC_PRECISION", "NUMERIC_SCALE", "DATETIME_PRECISION", "IS_NULLABLE")
SCHEMAS = ("dbo", "land", "ehr", "stage")
BULK_OPTIONS = ("FORMAT = 'CSV', FIRSTROW = 2, FIELDQUOTE = '\"', FIELDTERMINATOR = ',', CODEPAGE = '65001', "
                "ROWTERMINATOR = '0x0a', KEEPNULLS, TABLOCK, MAXERRORS = 0")
PATIENT, SHARED, REFERENCE = "patient", "shared", "reference"
EHR_PATIENT_COLUMN = "Client_Record_Number_1"  # 'Client Record Number 1' = PM PatientId in the signed-off EHR queries
STAMP_COLUMNS = ("sync_run_id", "sync_batch_id")
IDS_PER_INSERT = 1000                          # rows per INSERT ... VALUES (the T-SQL limit)

_PLAIN = frozenset({"bigint", "int", "smallint", "tinyint", "bit", "money", "smallmoney", "real", "date",
                    "uniqueidentifier", "xml"})
_SIZED = frozenset({"char", "varchar", "nchar", "nvarchar", "binary", "varbinary"})
_FIXED = {"datetime": "datetime2(6)", "smalldatetime": "datetime2(6)", "datetime2": "datetime2(6)",
          "timestamp": "varbinary(8)", "rowversion": "varbinary(8)", "text": "varchar(max)", "ntext": "nvarchar(max)",
          "image": "varbinary(max)"}
_STYLE = {"datetime2": 126, "date": 126, "datetimeoffset": 127}  # ISO-8601 as written by the agent (isoformat)


class StageSchemaError(ValueError):
    def __init__(self, code: str, table: str = "", detail: str = ""):
        super().__init__(code + (f" table={table}" if table else "") + (f" detail={detail}" if detail else ""))
        self.code = code
        self.table = table
        self.detail = detail


@dataclass(frozen=True)
class Column:
    name: str
    ordinal: int
    data_type: str
    max_length: int | None   # characters; -1 = max
    precision: int | None
    scale: int | None
    datetime_precision: int | None
    nullable: bool


@dataclass(frozen=True)
class TableSpec:
    """How a staged PM table is replaced. patient: the batch's patients' rows are deleted through `owner` (the column holding
    the PatientProfileId, or - with `via` - the column linking to the `via` table, whose own owner holds it), restricted to
    `only` (column, value) when set; shared / reference: upserted by `key` only, never deleted by patient."""
    table: str
    key: str
    kind: str
    owner: str = ""
    via: str = ""
    only: tuple[str, int] | None = None


# Delete order: children before the parents their ownership path goes through. Same paths as the agent's PATIENT_KEY.
# PatientContacts is shared like in the agent (SHARED_TABLES): deleting it by patient could drop a contact another
# patient (in another batch) still links to.
TABLES = (
    TableSpec("PatientVisitDiags", "PatientVisitDiagsId", PATIENT, owner="PatientVisitId", via="PatientVisit"),
    TableSpec("PatientVisitProcs", "PatientVisitProcsId", PATIENT, owner="PatientVisitId", via="PatientVisit"),
    TableSpec("PatientVisit", "PatientVisitId", PATIENT, owner="PatientProfileId"),
    TableSpec("Appointments", "AppointmentsId", PATIENT, owner="OwnerId", only=("ApptKind", 1)),
    TableSpec("PatientInsurance", "PatientInsuranceId", PATIENT, owner="PatientProfileId"),
    TableSpec("PatientRelationship", "PatientRelationshipId", PATIENT, owner="PatientProfileId"),
    TableSpec("PatientRace", "PatientRaceId", PATIENT, owner="PatientProfileId"),
    TableSpec("PatientProfile", "PatientProfileId", PATIENT, owner="PatientProfileId"),
    TableSpec("Guarantor", "GuarantorId", SHARED),
    TableSpec("Employer", "EmployerId", SHARED),
    TableSpec("PatientContacts", "PatientContactsId", SHARED),
    TableSpec("DoctorFacility", "DoctorFacilityId", REFERENCE),
    TableSpec("MedLists", "MedListsId", REFERENCE),
    TableSpec("InsuranceCarriers", "InsuranceCarriersId", REFERENCE),
    TableSpec("ApptType", "ApptTypeId", REFERENCE),
    TableSpec("Language", "LanguageId", REFERENCE),
)
SPEC = {s.table: s for s in TABLES}


# ---------- identifiers and literals ----------

def quote(name: str) -> str:
    if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
        raise StageSchemaError("STAGE_BAD_IDENTIFIER")
    return f"[{name}]"


def _object(schema: str, table: str) -> str:
    if schema not in SCHEMAS:
        raise StageSchemaError("STAGE_BAD_IDENTIFIER")
    return f"{schema}.{quote(table)}"


def _literal(value: str) -> str:
    if not isinstance(value, str) or not LITERAL.fullmatch(value) or value in (".", ".."):
        raise StageSchemaError("STAGE_BAD_LITERAL")
    return f"N'{value}'"


def _path(value: str) -> str:
    if not isinstance(value, str) or not PATH.fullmatch(value) or "/../" in value + "/" or "//" in value:
        raise StageSchemaError("STAGE_BAD_LITERAL")
    return f"'{value}'"


# ---------- schema rows ----------

def _int(value: str) -> int | None:
    return None if value == "" else int(value)


def parse_columns(rows: Iterable[Sequence[str]]) -> dict[str, list[Column]]:
    """_columns CSV rows (header first, empty = NULL) -> {table: columns in ordinal order}."""
    rows = iter(rows)
    header = next(rows, None)
    if header is None or [h.upper() for h in header] != list(COLUMNS_HEADER):
        raise StageSchemaError("STAGE_COLUMNS_INVALID")
    tables: dict[str, list[Column]] = {}
    for row in rows:
        if len(row) != len(COLUMNS_HEADER) or row[8] not in ("YES", "NO"):
            raise StageSchemaError("STAGE_COLUMNS_INVALID", row[0] if row else "")
        try:
            column = Column(row[1], int(row[2]), row[3].lower(), _int(row[4]), _int(row[5]), _int(row[6]), _int(row[7]),
                            row[8] == "YES")
        except ValueError:
            raise StageSchemaError("STAGE_COLUMNS_INVALID", row[0]) from None
        tables.setdefault(row[0], []).append(column)
    for table, cols in tables.items():
        if len({c.name.casefold() for c in cols}) != len(cols) or len({c.ordinal for c in cols}) != len(cols):
            raise StageSchemaError("STAGE_COLUMNS_INVALID", table)
        cols.sort(key=lambda c: c.ordinal)
    return tables


def stage_type(col: Column) -> str:
    """The staging column type: the source type, length, precision and scale, except datetime / smalldatetime / datetime2
    -> datetime2(6) (the agent writes up to 6 fractional digits), timestamp / rowversion -> varbinary(8), text / ntext /
    image -> varchar(max) / nvarchar(max) / varbinary(max). Applied to a staging column it returns its own type."""
    t = col.data_type.lower()
    if t in _FIXED:
        return _FIXED[t]
    if t in _PLAIN:
        return t
    if t == "float" and col.precision in (None, 53):
        return "float"
    if t in ("decimal", "numeric") and col.precision is not None and col.scale is not None:
        return f"{t}({col.precision},{col.scale})"
    if t in _SIZED and col.max_length is not None:
        return f"{t}({'max' if col.max_length == -1 else col.max_length})"
    if t in ("time", "datetimeoffset") and col.datetime_precision is not None:
        return f"{t}({col.datetime_precision})"
    raise StageSchemaError("STAGE_UNKNOWN_TYPE", detail=t)


def _present(src: str) -> str:
    """Empty landing text -> NULL (the agent writes NULL as an empty field); whitespace-only text is kept, unlike NULLIF."""
    return f"CASE WHEN DATALENGTH({src}) > 0 THEN {src} END"


def convert_expr(col: Column, alias: str = "l") -> str:
    """The landing text (nvarchar) of the column converted to its staging type; a value that does not convert is NULL
    (counted by load_sql as NULLED). bit from 1/0/True/False, binary from hex, date/times from ISO-8601."""
    src = f"{alias}.{quote(col.name)}"
    target = stage_type(col)
    base = target.split("(")[0]
    if base == "bit":
        return f"CASE WHEN {src} IN (N'1', N'True') THEN CAST(1 AS bit) WHEN {src} IN (N'0', N'False') THEN CAST(0 AS bit) END"
    if base in ("binary", "varbinary"):
        return f"TRY_CONVERT({target}, CAST({_present(src)} AS varchar(max)), 2)"
    style = f", {_STYLE[base]}" if base in _STYLE else ""
    return f"TRY_CONVERT({target}, {_present(src)}{style})"


def nulled_expr(col: Column, alias: str = "l") -> str:
    """1 when the landing value is non-empty but converts to NULL, else 0."""
    src = f"{alias}.{quote(col.name)}"
    return f"CASE WHEN DATALENGTH({src}) > 0 AND {convert_expr(col, alias)} IS NULL THEN 1 ELSE 0 END"


# ---------- DDL ----------

def create_table_sql(table: str, cols: Sequence[Column], key: str | None = None, schema: str = "dbo") -> str:
    """The staging table if missing: same columns, all NULLable, no constraint but a unique clustered index on the key."""
    name = _object(schema, table)
    body = ", ".join(f"{quote(c.name)} {stage_type(c)} NULL" for c in cols)
    index = f"    CREATE UNIQUE CLUSTERED INDEX [ux_key] ON {name} ({quote(key)});\n" if key else ""
    return f"IF OBJECT_ID(N'{name}', N'U') IS NULL\nBEGIN\n    CREATE TABLE {name} ({body});\n{index}END;"


def landing_table_sql(table: str, cols: Sequence[Column]) -> str:
    """The landing table, recreated (empty, and with the file's current columns): every column nvarchar(max) NULL."""
    name = _object("land", table)
    body = ", ".join(f"{quote(c.name)} nvarchar(max) NULL" for c in cols)
    return f"DROP TABLE IF EXISTS {name};\nCREATE TABLE {name} ({body});"


def text_columns(names: Sequence[str]) -> list[Column]:
    return [Column(n, i, "nvarchar", -1, None, None, None, True) for i, n in enumerate(names, start=1)]


# ---------- drift ----------

def signature(cols: Sequence[Column]) -> list[tuple[str, str]]:
    return [(c.name.casefold(), stage_type(c)) for c in cols]


def drifted(expected: Mapping[str, Sequence[Column]], existing: Mapping[str, Sequence[Column]]) -> list[str]:
    """Tables that already exist in staging with another column list (added / removed / retyped / reordered column) than
    the expected one. A table not yet in staging is not drift: it is created."""
    return sorted(t for t, cols in expected.items() if t in existing and signature(existing[t]) != signature(cols))


def header_matches(header: Sequence[str], cols: Sequence[Column]) -> bool:
    """The CSV header names the schema's columns in the schema's order (case-insensitive, as SQL Server is)."""
    return [h.casefold() for h in header] == [c.name.casefold() for c in cols]


# ---------- EHR segment files ----------

def ehr_identifier(raw: str) -> str:
    """Rule for EHR CSV headers and file stems: every character other than A-Z a-z 0-9 _ becomes '_' (one each, so
    'Client Record Number 1' -> 'Client_Record_Number_1'); a leading digit gets a '_' prefix."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    name = f"_{name}" if name[:1].isdigit() else name
    quote(name)
    return name


def ehr_header(header: Sequence[str]) -> list[str]:
    names = [ehr_identifier(h) for h in header]
    folded = [n.casefold() for n in names]
    if len(set(folded)) != len(folded) or set(folded) & set(STAMP_COLUMNS):
        raise StageSchemaError("STAGE_BAD_IDENTIFIER")
    return names


def ehr_table(stem: str) -> str:
    return ehr_identifier(stem).lower()


def ehr_columns(names: Sequence[str]) -> list[Column]:
    """The staging columns of an EHR segment table: the file's columns as nvarchar(max), then the batch stamp."""
    stamps = [Column(n, len(names) + i, "varchar", 64, None, None, None, True) for i, n in enumerate(STAMP_COLUMNS, start=1)]
    return text_columns(names) + stamps


# ---------- the schema round trip on the box ----------

def source_columns_sql(run_id: str, path: str) -> str:
    """Reload the run's source schema (the _columns file at `path` on the box) into stage.source_columns."""
    run, cols = _literal(run_id), ", ".join(f"[{h}] nvarchar(max) NULL" for h in COLUMNS_HEADER)
    ints = ", ".join(f"CONVERT(int, NULLIF([{h}], N''))" for h in COLUMNS_HEADER[4:8])
    return ("SET NOCOUNT ON;\nSET XACT_ABORT ON;\nBEGIN TRANSACTION;\n"
            f"CREATE TABLE #columns ({cols});\n"
            f"BULK INSERT #columns FROM {_path(path)} WITH ({BULK_OPTIONS});\n"
            f"DELETE FROM stage.source_columns WHERE run_id = {run};\n"
            "INSERT stage.source_columns (run_id, table_name, column_name, ordinal_position, data_type,\n"
            "       character_maximum_length, numeric_precision, numeric_scale, datetime_precision, is_nullable)\n"
            f"SELECT {run}, [TABLE_NAME], [COLUMN_NAME], CONVERT(int, [ORDINAL_POSITION]), [DATA_TYPE],\n"
            f"       {ints}, [IS_NULLABLE]\n  FROM #columns;\n"
            "COMMIT TRANSACTION;\n")


def _tsv(tag: str, *exprs: str) -> str:
    return f"CONCAT(N'{tag}', " + ", ".join(f"CHAR(9), {e}" for e in exprs) + ")"


def schema_sql(run_id: str) -> str:
    """Read-only: the run's source schema (S lines) and the existing staging columns of dbo and ehr (E lines, table as
    schema.table), one tab-separated line each in COLUMNS_HEADER order."""
    source = _tsv("S", "table_name", "column_name", "ordinal_position", "data_type", "character_maximum_length",
                  "numeric_precision", "numeric_scale", "datetime_precision", "is_nullable")
    staged = _tsv("E", "TABLE_SCHEMA + N'.' + TABLE_NAME", *COLUMNS_HEADER[1:])
    return ("SET NOCOUNT ON;\n"
            f"SELECT {source}\n  FROM stage.source_columns WHERE run_id = {_literal(run_id)} "
            "ORDER BY table_name, ordinal_position;\n"
            f"SELECT {staged}\n  FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA IN (N'dbo', N'ehr') "
            "ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION;\n")


def parse_schema(lines: Iterable[str]) -> tuple[dict[str, list[Column]], dict[str, list[Column]]]:
    """schema_sql output -> (source schema of the run, existing staging columns keyed 'dbo.T' / 'ehr.t')."""
    parts: dict[str, list[list[str]]] = {"S": [], "E": []}
    for line in lines:
        line = line.rstrip("\r\n")
        if not line.strip():
            continue
        fields = line.split("\t")
        if fields[0] not in parts:
            raise StageSchemaError("STAGE_SCHEMA_OUTPUT")
        parts[fields[0]].append(fields[1:])
    return parse_columns([COLUMNS_HEADER, *parts["S"]]), parse_columns([COLUMNS_HEADER, *parts["E"]])


# ---------- the load script of one batch ----------

@dataclass(frozen=True)
class BatchFiles:
    """One downloaded batch on the box: pm/<stem>.csv and ehr/<stem>.csv headers (files read for their header only)."""
    run_id: str
    batch_id: str
    patient_ids: tuple[int, ...]
    folder: str                          # /data/sync/<run_id>/<batch_id>
    pm: Mapping[str, Sequence[str]]      # file stem -> CSV header: <Table>, ref_<Table>, ref__columns
    ehr: Mapping[str, Sequence[str]]     # file stem -> CSV header: EHR_Sxx_<query key>
    include_reference: bool


@dataclass(frozen=True)
class _Load:
    name: str            # marker / batch_log name
    target: str          # dbo.[T] / ehr.[t]
    landing: str         # land.[...]
    path: str            # file on the box
    cols: list[Column]   # landing columns (= staging columns for PM; EHR adds the stamp)
    spec: TableSpec | None


_GUARD = "IF @@TRANCOUNT <> 1 THROW 50001, N'@@ERROR=STAGE_NO_TRANSACTION', 1;"
_IDS = "(SELECT patient_profile_id FROM #batch_ids)"


def _pm_stems(include_reference: bool) -> dict[str, str]:
    """file stem -> table expected in pm/ (all of them required)."""
    stems = {s.table: s.table for s in TABLES if s.kind != REFERENCE}
    if include_reference:
        stems.update({f"ref_{s.table}": s.table for s in TABLES if s.kind == REFERENCE})
    return stems


def _plan(batch: BatchFiles, source: Mapping[str, Sequence[Column]],
          existing: Mapping[str, Sequence[Column]]) -> tuple[list[_Load], list[_Load]]:
    stems = _pm_stems(batch.include_reference)
    expected = set(stems) | ({"ref__columns"} if batch.include_reference else set())
    unexpected, missing = sorted(set(batch.pm) - expected), sorted(expected - set(batch.pm))
    if unexpected:
        raise StageSchemaError("STAGE_UNEXPECTED_FILE", unexpected[0])
    if missing:
        raise StageSchemaError("STAGE_FILE_MISSING", missing[0])
    shipped = {t.casefold(): cols for t, cols in source.items()}
    pm_loads = []
    for spec in (s for s in TABLES if s.table in stems.values()):
        stem = next(k for k, t in stems.items() if t == spec.table)
        cols = list(shipped.get(spec.table.casefold(), ()))
        if not cols:
            raise StageSchemaError("STAGE_COLUMNS_MISSING", spec.table)
        if not header_matches(batch.pm[stem], cols):
            raise StageSchemaError("STAGE_SCHEMA_DRIFT", spec.table)
        pm_loads.append(_Load(spec.table, _object("dbo", spec.table), _object("land", spec.table),
                              f"{batch.folder}/pm/{stem}.csv", cols, spec))
    ehr_loads = []
    for stem in sorted(batch.ehr):
        table = ehr_table(stem)
        try:
            names = ehr_header(batch.ehr[stem])
        except StageSchemaError as exc:
            raise StageSchemaError(exc.code, table) from None
        ehr_loads.append(_Load(table, _object("ehr", table), _object("land", table), f"{batch.folder}/ehr/{stem}.csv",
                               text_columns(names), None))
    if len({x.name.casefold() for x in pm_loads + ehr_loads}) != len(pm_loads) + len(ehr_loads):
        raise StageSchemaError("STAGE_BAD_IDENTIFIER")
    names = {f"dbo.{x.name}".casefold(): x.name for x in pm_loads} | {f"ehr.{x.name}".casefold(): x.name for x in ehr_loads}
    wanted = {f"dbo.{x.name}".casefold(): x.cols for x in pm_loads}
    wanted.update({f"ehr.{x.name}".casefold(): ehr_columns([c.name for c in x.cols]) for x in ehr_loads})
    drift = drifted(wanted, {t.casefold(): cols for t, cols in existing.items()})
    if drift:
        raise StageSchemaError("STAGE_SCHEMA_DRIFT", names[drift[0]])
    return pm_loads, ehr_loads


def _owner_delete(spec: TableSpec) -> str:
    where = f"t.{quote(spec.owner)} IN {_IDS}"
    if spec.via:
        parent = SPEC[spec.via]
        where = (f"t.{quote(spec.owner)} IN (SELECT v.{quote(parent.key)} FROM {_object('dbo', parent.table)} v\n"
                 f"     WHERE v.{quote(parent.owner)} IN {_IDS})")
    if spec.only:
        where = f"t.{quote(spec.only[0])} = {int(spec.only[1])} AND {where}"
    return f"DELETE t FROM {_object('dbo', spec.table)} t\n WHERE {where};"


def _capture_pm_ids() -> str:
    """PM PatientIds of the batch's patients as staged now: EHR rows are keyed by them."""
    pid = "CONVERT(nvarchar(450), p.[PatientId])"
    return (f"INSERT #pm_ids (pm_patient_id)\nSELECT DISTINCT {pid} FROM dbo.[PatientProfile] p\n"
            f" WHERE p.[PatientProfileId] IN {_IDS} AND p.[PatientId] IS NOT NULL\n"
            f"   AND NOT EXISTS (SELECT 1 FROM #pm_ids i WHERE i.pm_patient_id = {pid});")


def _count(seq: int, name: str, nulled: str) -> str:
    return f"INSERT #counts (seq, table_name, landed, loaded, nulled) VALUES ({seq}, N'{name}', @landed, @loaded, {nulled});"


def _pm_load(seq: int, x: _Load) -> str:
    key = next(c for c in x.cols if c.name.casefold() == x.spec.key.casefold())
    names = ", ".join(quote(c.name) for c in x.cols)
    nulled = " + ".join(nulled_expr(c) for c in x.cols)
    rows = ",\n       ".join(convert_expr(c) for c in x.cols)
    return (f"{_GUARD}\nDECLARE @landed bigint = (SELECT COUNT_BIG(*) FROM {x.landing});\n"
            f"DECLARE @nulled bigint = (SELECT ISNULL(SUM(CAST({nulled} AS bigint)), 0) FROM {x.landing} l);\n"
            "DECLARE @loaded bigint;\n"
            f"DELETE t FROM {x.target} t WHERE t.{quote(key.name)} IN (SELECT {convert_expr(key)} FROM {x.landing} l);\n"
            f"INSERT {x.target} ({names})\nSELECT {rows}\n  FROM {x.landing} l;\nSET @loaded = @@ROWCOUNT;\n"
            f"IF @loaded <> @landed THROW 50002, N'@@ERROR=LOAD_ROW_MISMATCH TABLE={x.name}', 1;\n"
            f"{_count(seq, x.name, '@nulled')}\nGO")


def _ehr_load(seq: int, x: _Load, run: str, batch: str) -> str:
    names = [c.name for c in x.cols]
    if EHR_PATIENT_COLUMN in names:  # rows of the batch's patients, by PM PatientId (old and new) or as shipped now
        crn = quote(EHR_PATIENT_COLUMN)
        delete = (f"DELETE t FROM {x.target} t\n WHERE t.{crn} IN (SELECT pm_patient_id FROM #pm_ids)\n"
                  f"    OR t.{crn} IN (SELECT l.{crn} FROM {x.landing} l);")
    else:  # no patient column (lookup output): replace what this batch loaded before
        delete = f"DELETE FROM {x.target} WHERE [sync_run_id] = {run} AND [sync_batch_id] = {batch};"
    cols = ", ".join(quote(n) for n in [*names, *STAMP_COLUMNS])
    rows = ", ".join(_present(f"l.{quote(n)}") for n in names)
    return (f"{_GUARD}\nDECLARE @landed bigint = (SELECT COUNT_BIG(*) FROM {x.landing});\nDECLARE @loaded bigint;\n"
            f"{delete}\nINSERT {x.target} ({cols})\nSELECT {rows}, {run}, {batch}\n  FROM {x.landing} l;\n"
            f"SET @loaded = @@ROWCOUNT;\n"
            f"IF @loaded <> @landed THROW 50002, N'@@ERROR=LOAD_ROW_MISMATCH TABLE={x.name}', 1;\n"
            f"{_count(seq, x.name, '0')}\nGO")


def load_sql(batch: BatchFiles, source: Mapping[str, Sequence[Column]], existing: Mapping[str, Sequence[Column]]) -> str:
    """The batch's load script for sqlcmd -b: inside ONE transaction (XACT_ABORT ON; every later GO batch re-checks it is
    still open) create missing staging tables, recreate and BULK INSERT the landing tables, delete the batch's patients'
    rows from the patient-owned PM tables through their ownership paths (children first), then per table delete the
    shipped keys and insert the converted rows (shared and reference tables: by key only); EHR tables likewise by PM
    PatientId; stage.batch_log and stage.patient_batch; COMMIT. Then one '@@TABLE=<name> LANDED=n LOADED=n NULLED=n' line
    per table and '@@DONE'. Re-running the same batch deletes and re-inserts the same rows."""
    run, bid = _literal(batch.run_id), _literal(batch.batch_id)
    _path(batch.folder)
    if not batch.patient_ids or any(type(i) is not int or not 0 < i < 2 ** 63 for i in batch.patient_ids):
        raise StageSchemaError("STAGE_BAD_PATIENT_IDS")
    ids = sorted(set(batch.patient_ids))
    pm_loads, ehr_loads = _plan(batch, source, existing)
    by_ehr_patient = any(EHR_PATIENT_COLUMN in [c.name for c in x.cols] for x in ehr_loads)
    out = [f"-- load of run {batch.run_id} batch {batch.batch_id}: {len(ids)} patients, {len(pm_loads)} PM and "
           f"{len(ehr_loads)} EHR files", ":on error exit", "SET NOCOUNT ON;", "SET XACT_ABORT ON;", "BEGIN TRANSACTION;",
           "CREATE TABLE #batch_ids (patient_profile_id bigint NOT NULL PRIMARY KEY);"]
    for start in range(0, len(ids), IDS_PER_INSERT):
        chunk = ids[start:start + IDS_PER_INSERT]
        values = ", ".join(f"({i})" for i in chunk)
        out.append(f"INSERT #batch_ids (patient_profile_id) VALUES {values};")
    out += ["CREATE TABLE #pm_ids (pm_patient_id nvarchar(450) NOT NULL PRIMARY KEY);",
            "CREATE TABLE #counts (seq int NOT NULL PRIMARY KEY, table_name sysname NOT NULL, landed bigint NOT NULL,\n"
            "                      loaded bigint NOT NULL, nulled bigint NOT NULL);", "GO", _GUARD]
    for x in pm_loads:
        out += [create_table_sql(x.name, x.cols, key=x.spec.key), landing_table_sql(x.name, x.cols)]
    for x in ehr_loads:
        out += [create_table_sql(x.name, ehr_columns([c.name for c in x.cols]), schema="ehr"),
                landing_table_sql(x.name, x.cols)]
    out += ["GO", _GUARD]
    out += [f"BULK INSERT {x.landing} FROM {_path(x.path)} WITH ({BULK_OPTIONS});" for x in pm_loads + ehr_loads]
    out += ["GO", _GUARD]
    if by_ehr_patient:
        out.append(_capture_pm_ids())
    out += [_owner_delete(x.spec) for x in pm_loads if x.spec.kind == PATIENT]
    out.append("GO")
    out += [_pm_load(seq, x) for seq, x in enumerate(pm_loads, start=1)]
    if by_ehr_patient:
        out += [_GUARD, _capture_pm_ids(), "GO"]
    out += [_ehr_load(seq, x, run, bid) for seq, x in enumerate(ehr_loads, start=len(pm_loads) + 1)]
    out += [_GUARD,
            f"DELETE FROM stage.batch_log WHERE run_id = {run} AND batch_id = {bid};",
            "INSERT stage.batch_log (run_id, batch_id, table_name, rows_landed, rows_loaded, conversion_nulls, loaded_at)\n"
            f"SELECT {run}, {bid}, table_name, landed, loaded, nulled, SYSUTCDATETIME() FROM #counts;",
            f"DELETE FROM stage.patient_batch WHERE patient_profile_id IN {_IDS};",
            "INSERT stage.patient_batch (patient_profile_id, run_id, batch_id, loaded_at)\n"
            f"SELECT patient_profile_id, {run}, {bid}, SYSUTCDATETIME() FROM #batch_ids;",
            "COMMIT TRANSACTION;", "GO",
            "SELECT CONCAT(N'@@TABLE=', table_name, N' LANDED=', landed, N' LOADED=', loaded, N' NULLED=', nulled)\n"
            "  FROM #counts ORDER BY seq;",
            "SELECT N'@@DONE';", "GO"]
    return "\n".join(out) + "\n"
