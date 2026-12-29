"""Reads the client's athenaFlow EHR (Oracle 11g, schema ML) strictly read-only for the sync agent by reusing the signed-off
clinical extraction runner ehr_bridge/clinical_extract.py: the by-person segment queries (sql/oregon_migration_queries/
3_ehr_extract) for a batch of PM PatientIds, the database server time (the change watermark), and the PM PatientIds whose
EHR rows changed since a watermark (oregon_sync/agent/sql/ehr/changed_patients.sql).

    db = clinical_extract.Db(password)             # read-only login ONASMARTLINKS; connects on first use
    source = EhrSource(db)
    watermark = source.server_time()               # '2026-11-23T14:05:09', server clock: the next run's `since`
    ids = source.changed_patients(previous)        # sorted distinct PM PatientIds changed at or after `previous`
    source.extract(ids, Path("out/ehr_batch1"))    # S00..S09: EHR_Sxx_*.csv.gz -> {query key: rows}
    EhrSource(db, user_pvids).extract(ids, out, DOCUMENT_SEGMENTS)   # S11 attached files, ona CTE bound to the user list
    db.close()

Read-only: every statement goes through clinical_extract.Db.fetch - read-only login, SET TRANSACTION READ ONLY, the
transaction ended after each query, call_timeout CALL_TIMEOUT_MS, transient faults retried with bounded backoff. Nothing is
created or written in the source.
Segments: extract runs S00..S09 by person (RUNNER_SEGMENTS, the default) and S11 (DOCUMENT_SEGMENTS, attached files - only
extract_documents asks for it). S10 (document text and audit trail, per-document :sdid queries) is not extracted by the
sync agent - an open follow-up; requesting it raises UNSUPPORTED_SEGMENT.
User list: user_pvids (the client's users, PVIDs only) is bound into the ona CTE of S09 / S11 (owner OR signer rule); empty
= the query's placeholder (practice_owned UNCONFIRMED, nothing excluded by ownership).
PHI: extract files are written only in out_dir, a local folder (no UNC share / \\\\tsclient) that must be empty or not exist
(one fresh folder per command, so a retry never mixes two runs); only EHR_Sxx_*.csv.gz files are left there.
changed_patients drops ids that fail the PM PatientId rule (count logged, never the value).
Errors (EhrSourceError) carry a code, a segment / query name and an exception class name only, original chained; logs hold
counts only; PM PatientIds are never echoed.
Import layout: ehr_bridge/ and oregon_sync/ side by side in one folder that is on sys.path (ehr_bridge is used as a namespace
package and puts its own folder on sys.path for segment_test), with the query pack at <folder>/queries or
<folder>/sql/oregon_migration_queries (segment_test.PACK)."""
from __future__ import annotations

import csv
import gzip
import io
import logging
import re
import shutil
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from ehr_bridge import clinical_extract
from oregon_sync.agent.note_page import Location, clinic_location
from oregon_sync.common import query_pack

RUNNER_SEGMENTS = ("S00", "S01", "S02", "S03", "S04", "S05", "S06", "S07", "S08", "S09")
DOCUMENT_SEGMENTS = ("S11",)
IMAGE_SEGMENTS = ("S12",)                             # images stored inside the database (extract_ehr_images, 2.7.0)
IMAGE_SQL = "SELECT IMAGE FROM ML.DOCIMAGES WHERE PIC_ID = :pic_id AND SDID = :sdid"
# a note stored as XML / other MIME data (3.8.3): its segments, originals first, then appended ones (LINKID = first DDID)
DOCDATA2_SQL = "SELECT DATA FROM ML.DOCDATA2 WHERE SDID = :sdid ORDER BY CASE WHEN NVL(LINKID, 0) = 0 THEN 0 ELSE 1 END, DDID"
NOTE_TEXT_FILE = "EHR_S10_document_text_and_audit_trail.sql"   # Query A: note chunks; C / D: print signatures and header
SIGN_ACTIONS = {6: "initial", 7: "final", 8: "additional"}       # DOCCONTB.CONTB_ACTION signature codes (Query C)
NAME_PARTS = (("first", "first_name"), ("middle", "middle_name"), ("last", "last_name"), ("suffix", "name_suffix"))
LOCATION_PARTS = ("line_1", "line_2", "city", "state", "zip", "phone", "fax")
LOCATIONS_SQL = """SELECT TO_CHAR(LOCID) AS location_id, ADDRESS1 AS line_1, ADDRESS2 AS line_2, CITY AS city, STATE AS state, ZIP AS zip,
       PRIMPHONE AS phone, FAXPHONE AS fax FROM ML.LOCREG"""                 # practice data, no patient
SERVER_TIME_SQL = """SELECT TO_CHAR(SYSTIMESTAMP, 'YYYY-MM-DD"T"HH24:MI:SS') FROM DUAL"""
CHANGED_PATIENTS_FILE = Path(__file__).resolve().parent.parent / "sql" / "ehr" / "changed_patients.sql"
_ROOT = Path(__file__).resolve().parents[3]          # the bundle folder (or the repo root)
USER_LIST_FILES = (_ROOT / "ref" / "ona_user_pvids.csv",                        # in the agent bundle
                   _ROOT / "etl" / "ref" / "oregano" / "ona_user_pvids.csv")    # in the repo
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
RUNNER_BOOKKEEPING = ("manifest.json", "manifest.tmp")   # clinical_extract.Progress resume state: not needed, removed
COPY_BYTES = 1 << 20

_log = logging.getLogger(__name__)


class EhrSourceError(RuntimeError):
    def __init__(self, code: str, segment: str = "*", error: str = ""):
        super().__init__(f"{code} segment={segment}" + (f" error={error}" if error else ""))
        self.code = code
        self.segment = segment
        self.error = error


class _ReportStop(Exception):
    """Raised from inside the row writer to stop a report; Db.stream wraps it, report() unwraps the code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------- pure helpers (unit tested) ----------

def is_timestamp(value: object) -> bool:
    """True for a real date-time written 'YYYY-MM-DDTHH:MM:SS' (the server_time() format)."""
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return True


def validated_ids(pm_patient_ids: Sequence[str]) -> list[str]:
    """Sorted distinct PM PatientIds, each valid by the runner's rule (segment_test.valid_pm_id); the value is never echoed."""
    ids = list(pm_patient_ids)
    if not ids:
        raise EhrSourceError("NO_PATIENT_IDS")
    if not all(isinstance(i, str) and clinical_extract.st.valid_pm_id(i) for i in ids):
        raise EhrSourceError("INVALID_PM_ID")
    return sorted(set(ids))


def check_segments(segments: Sequence[str]) -> None:
    if not segments:
        raise EhrSourceError("NO_SEGMENTS")
    for seg in segments:
        if seg not in RUNNER_SEGMENTS + DOCUMENT_SEGMENTS + IMAGE_SEGMENTS:
            raise EhrSourceError("UNSUPPORTED_SEGMENT", seg)
        if not clinical_extract.segment_files(clinical_extract.SEGMENT_DIR, [seg]):
            raise EhrSourceError("SEGMENT_QUERY_MISSING", seg)


# ---------- I/O ----------

def load_user_pvids(candidates: Sequence[Path] = USER_LIST_FILES) -> tuple[str, ...]:
    """The client's user list (PVIDs only) from the first file that exists; () when none does (S09 / S11 keep their
    placeholder and extract_documents is refused). A malformed file -> EhrSourceError USER_LIST_INVALID (never a value)."""
    for path in candidates:
        if path.is_file():
            try:
                return tuple(clinical_extract.read_user_pvids(path))
            except (OSError, clinical_extract.ExtractError) as exc:
                raise EhrSourceError("USER_LIST_INVALID", "ona", type(exc).__name__) from exc
    return ()


def _gzip_replace(plain: Path) -> None:
    """<name>.csv -> <name>.csv.gz (streamed, mtime 0, via .part renamed when complete); the plain file is removed always."""
    target = plain.with_name(plain.name + ".gz")
    part = target.with_name(target.name + ".part")
    try:
        with open(plain, "rb") as src, open(part, "wb") as raw, \
                gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            shutil.copyfileobj(src, gz, COPY_BYTES)
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
        plain.unlink(missing_ok=True)


def _single_statement(path: Path) -> str:
    stmts = clinical_extract.st.statements(path.read_text(encoding="utf-8"))
    if len(stmts) != 1:
        raise EhrSourceError("EHR_QUERY_INVALID", path.stem)
    return stmts[0]


class EhrSource:
    def __init__(self, db: clinical_extract.Db, user_pvids: Sequence[str] = ()):
        self._db = db
        self.user_pvids = tuple(user_pvids)

    def limits(self, call_timeout_ms: int, max_attempts: int, total_s: float):
        """Time limits for one command (context manager): see clinical_extract.Db.limits."""
        return self._db.limits(call_timeout_ms, max_attempts, total_s)

    def extract(self, pm_patient_ids: Sequence[str], out_dir: Path,
                segments: Sequence[str] = RUNNER_SEGMENTS) -> dict[str, int]:
        """Rows per query key; EHR_Sxx_*.csv.gz in out_dir. After any EhrSourceError the caller must treat out_dir as
        garbage (delete it) and use a fresh directory for the retry."""
        check_segments(segments)
        ids = validated_ids(pm_patient_ids)
        if clinical_extract.network_path(str(out_dir)):
            raise EhrSourceError("OUT_DIR_NOT_LOCAL")
        if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
            raise EhrSourceError("OUT_DIR_NOT_EMPTY")
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            counts = clinical_extract.extract_for_ids(self._db, ids, out_dir, list(segments),
                                                      user_pvids=list(self.user_pvids) or None)
            for plain in sorted(out_dir.glob("*.csv")):
                _gzip_replace(plain)
        except clinical_extract.QueriesFailed as exc:
            raise EhrSourceError("EHR_EXTRACT_FAILED", ",".join(exc.keys), type(exc).__name__) from exc
        except Exception as exc:
            raise EhrSourceError("EHR_EXTRACT_FAILED", "*", type(exc).__name__) from exc
        finally:
            for leftover in [*out_dir.glob("*.csv"), *(out_dir / name for name in RUNNER_BOOKKEEPING)]:
                leftover.unlink(missing_ok=True)
        _log.info("EHR extract: %d patients; %s", len(ids), ", ".join(f"{k} {v} rows" for k, v in counts.items()))
        return counts

    def report(self, sql: str, out_path: Path, max_rows: int, patient_level: bool = False) -> int:
        """One signed-pack report query streamed to out_path (gzip CSV); returns the row count. The header is checked first:
        a column that identifies a patient stops it (REPORT_IDENTIFIES_PATIENTS) before any row is written; more than
        max_rows rows stops it (REPORT_TOO_MANY_ROWS). A patient_level query (signed as such, 3.7.0) skips the identifier
        check only; the row limit stays. On any error out_path is removed. A database fault is
        EHR_REPORT_FAILED with the runner's error (clinical_extract.Transient for a transient one) chained."""
        if clinical_extract.network_path(str(out_path)):
            raise EhrSourceError("OUT_DIR_NOT_LOCAL", "report")
        written = 0
        try:
            with open(out_path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz, \
                    io.TextIOWrapper(gz, encoding="utf-8", newline="") as text:
                out = csv.writer(text, lineterminator="\n")

                def header(columns: list[str]) -> None:
                    if not patient_level and query_pack.identifying_columns(columns):
                        raise _ReportStop("REPORT_IDENTIFIES_PATIENTS")
                    out.writerow(columns)

                def rows(batch: Sequence[Sequence[object]]) -> None:
                    nonlocal written
                    if written + len(batch) > max_rows:
                        raise _ReportStop("REPORT_TOO_MANY_ROWS")
                    out.writerows([clinical_extract.cell(v) for v in row] for row in batch)
                    written += len(batch)

                total = self._db.stream(sql, header, rows)
        except clinical_extract.ExtractError as exc:
            out_path.unlink(missing_ok=True)
            if isinstance(exc.__cause__, _ReportStop):
                raise EhrSourceError(exc.__cause__.code, "report") from None
            raise EhrSourceError("EHR_REPORT_FAILED", "report", type(exc).__name__) from exc
        except BaseException:
            out_path.unlink(missing_ok=True)
            raise
        _log.info("EHR report: %d rows", total)
        return total

    def image(self, image_id: str, document_id: str, max_bytes: int) -> bytes | None:
        """The stored bytes of one embedded image (ML.DOCIMAGES.IMAGE) as they are; None when the row or value is missing.
        Ids are bound, never formatted into the SQL; a database fault -> EHR_IMAGE_READ_FAILED."""
        if not (str(image_id).isdigit() and str(document_id).isdigit()):
            raise EhrSourceError("INVALID_ID", "S12")
        try:
            return self._db.fetch_blob(IMAGE_SQL, {"pic_id": str(image_id), "sdid": str(document_id)}, max_bytes)
        except clinical_extract.ExtractError as exc:
            raise EhrSourceError("EHR_IMAGE_READ_FAILED", "S12", type(exc).__name__) from exc

    def _note_statements(self, document_id: str) -> list[str]:
        if not str(document_id).isdigit():
            raise EhrSourceError("INVALID_ID", "S10")
        path = clinical_extract.SEGMENT_DIR / NOTE_TEXT_FILE
        stmts = clinical_extract.st.statements(path.read_text(encoding="utf-8")) if path.is_file() else []
        if len(stmts) < 6:
            raise EhrSourceError("SEGMENT_QUERY_MISSING", "S10")
        return stmts

    def note_text(self, document_id: str) -> list[tuple[str, str, str]]:
        """The text of one note as stored (S10 Query A): (is_addendum '0' / '1', part document id, chunk text) in the
        query's order - the note's chunks, then each signed addendum's. A database fault -> EHR_NOTE_READ_FAILED."""
        stmts = self._note_statements(document_id)
        try:
            cols, rows = self._db.fetch(stmts[0], None, {"sdid": str(document_id)})
        except clinical_extract.ExtractError as exc:
            raise EhrSourceError("EHR_NOTE_READ_FAILED", "S10", type(exc).__name__) from exc
        at = {c: cols.index(c) for c in ("is_addendum", "part_document_id", "chunk_text")}
        return [(clinical_extract.cell(r[at["is_addendum"]]), clinical_extract.cell(r[at["part_document_id"]]),
                 clinical_extract.cell(r[at["chunk_text"]])) for r in rows]

    def note_data2(self, document_id: str, max_bytes: int) -> list[bytes]:
        """The ML.DOCDATA2 segments of one note (agent 3.8.3: XML and other MIME documents keep their content there, not in
        DOCDATA), bytes as stored in segment order; [] when it has none. Larger than max_bytes together -> ValueError, nothing
        read. The id is bound; a database fault -> EHR_NOTE_READ_FAILED."""
        if not str(document_id).isdigit():
            raise EhrSourceError("INVALID_ID", "S10")
        try:
            return self._db.fetch_blobs(DOCDATA2_SQL, {"sdid": str(document_id)}, max_bytes)
        except clinical_extract.ExtractError as exc:
            raise EhrSourceError("EHR_NOTE_READ_FAILED", "S10", type(exc).__name__) from exc

    def locations(self) -> dict[str, Location]:
        """The clinic lines of the encounter header per location id (agent 3.5.0). A fault -> EHR_LOCATIONS_READ_FAILED."""
        try:
            _cols, rows = self._db.fetch(LOCATIONS_SQL, None, {})
        except clinical_extract.ExtractError as exc:
            raise EhrSourceError("EHR_LOCATIONS_READ_FAILED", "locations", type(exc).__name__) from exc
        return {clinical_extract.cell(r[0]): clinic_location(
            dict(zip(LOCATION_PARTS, map(clinical_extract.cell, r[1:]), strict=True))) for r in rows}

    def note_print(self, document_id: str) -> dict:
        """What the athenaFlow print adds around one stored note (agent 3.1.0, Stage 3 encounter PDF): the patient's home
        phone and the owning provider's name parts (S10 Query D), and the note's and its signed addenda's signatures
        in signing order (Query C) - {"home_phone", "provider": {first, middle, last, suffix} or {}, "signatures":
        [{part, time, action initial|final|additional, user (the name at signing), note, first, middle, last, suffix}]}.
        Agent 3.3.0 adds "filed": [{time, note}], the imports of the attached files (Query E), and "header": {middle,
        work_phone, insurance: {name, plan, group}} (D, F); insurance is {} without one clear primary plan.
        A database fault -> EHR_NOTE_PRINT_READ_FAILED."""
        stmts = self._note_statements(document_id)
        try:
            sig_cols, sig_rows = self._db.fetch(stmts[2], None, {"sdid": str(document_id)})
            head_cols, head_rows = self._db.fetch(stmts[3], None, {"sdid": str(document_id)})
            filed_cols, filed_rows = self._db.fetch(stmts[4], None, {"sdid": str(document_id)})
            plan_cols, plan_rows = self._db.fetch(stmts[5], None, {"sdid": str(document_id)})
        except clinical_extract.ExtractError as exc:
            raise EhrSourceError("EHR_NOTE_PRINT_READ_FAILED", "S10", type(exc).__name__) from exc

        def cells(cols: list[str], row, **wanted: str) -> dict[str, str]:
            return {k: clinical_extract.cell(row[cols.index(c)]) for k, c in wanted.items()}

        def names(cols: list[str], row) -> dict[str, str]:
            return cells(cols, row, **dict(NAME_PARTS))
        signatures = [{"part": clinical_extract.cell(r[sig_cols.index("part_document_id")]),
                       "time": clinical_extract.cell(r[sig_cols.index("sign_time")]),
                       "action": SIGN_ACTIONS.get(int(r[sig_cols.index("sign_action")]), "other"),
                       **cells(sig_cols, r, user="user_name", note="sign_note"), **names(sig_cols, r)}
                      for r in sig_rows]
        head = head_rows[0] if head_rows else None
        provider = names(head_cols, head) if head is not None and any(
            head[head_cols.index(c)] for _k, c in NAME_PARTS) else {}
        plans = [cells(plan_cols, r, name="plan_name", plan="plan_code", group="group_no") for r in plan_rows]
        person = (cells(head_cols, head, middle="patient_middle", work_phone="work_phone") if head is not None
                  else {"middle": "", "work_phone": ""})
        return {"home_phone": clinical_extract.cell(head[head_cols.index("home_phone")]) if head is not None else "",
                "provider": provider, "signatures": signatures,
                "filed": [cells(filed_cols, r, time="filed_time", note="filed_note") for r in filed_rows],
                "header": {**person, "insurance": plans[0] if plans and all(p == plans[0] for p in plans) else {}}}

    def server_time(self) -> str:
        try:
            _, rows = self._db.fetch(SERVER_TIME_SQL, None)
        except clinical_extract.ExtractError as exc:
            raise EhrSourceError("EHR_SERVER_TIME_FAILED", "server_time", type(exc).__name__) from exc
        value = rows[0][0] if rows else None
        if not is_timestamp(value):
            raise EhrSourceError("EHR_SERVER_TIME_INVALID", "server_time")
        return value

    def changed_patients(self, since: str) -> list[str]:
        if not is_timestamp(since):
            raise EhrSourceError("INVALID_SINCE", "changed_patients")
        sql = _single_statement(CHANGED_PATIENTS_FILE)
        try:
            _, rows = self._db.fetch(sql, None, {"since": since})
        except clinical_extract.ExtractError as exc:
            raise EhrSourceError("EHR_CHANGED_PATIENTS_FAILED", "changed_patients", type(exc).__name__) from exc
        found = {str(r[0]) for r in rows if r[0] is not None}
        ids = sorted(i for i in found if clinical_extract.st.valid_pm_id(i))
        _log.info("EHR changed patients: %d (%d invalid ids skipped)", len(ids), len(found) - len(ids))
        return ids
