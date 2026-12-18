"""Signed query packs: the read-only report queries the agent may run on request, published by us to S3 and verified by the
agent before anything runs. Shared by the publisher (oregon_sync/tools/query_pack_tool.py) and the agent
(oregon_sync/agent/query_packs.py).

    data = manifest_bytes(manifest_dict)            # canonical JSON (sorted keys, no spaces) - what is signed
    sig = sign(key, data)                           # hex HMAC-SHA256, key = 32 bytes (parse_key(hex))
    verify(key, data, sig)                          # constant-time compare; False for any change or a malformed signature
    manifest = parse_manifest(data)                 # Manifest; PackError("PACK_INVALID") if anything is off
    sql = check_read_only(text)                     # exactly one SELECT / WITH statement, else PackError("QUERY_NOT_READ_ONLY")
    identifying_columns(["PID", "PATIENTS"])        # ["PID"]: output columns that would identify a patient

S3 layout: <client folder>/query-packs/<pack>/manifest.json, manifest.sig, <id>.sql. A pack version is immutable.
The read-only check is a second layer: the database logins are read-only already. PackError messages hold a code only,
never SQL text or values."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass

FORMAT = 1
SOURCES = ("ehr", "pm")                 # athenaFlow (Oracle); PM (SQL Server, single SELECT - agent 2.4.0 and later)
KEY_BYTES = 32
MAX_ROWS_LIMIT = 1_000_000
DEFAULT_MAX_ROWS = 200_000
MANIFEST, SIGNATURE = "manifest.json", "manifest.sig"
_VERSION = re.compile(r"\d{8}\.\d{1,3}")
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_SHA = re.compile(r"[0-9a-f]{64}")
_ENTRY_KEYS = {"id", "source", "file", "sha256", "after_hours", "max_rows", "origin"}
_OPTIONAL_KEYS = {"heavy", "kind", "patient_level"}  # each written only when it applies (heavy / patient_level: true;
                                                     # kind: "extract")
KINDS = ("report", "extract")       # extract (agent 3.0.0): a patient-level PM file for athena, run by run_extract only
# patient_level (agent 3.7.0): a report allowed to return patient identifiers (e.g. example charts for a call). It is uploaded
# with the patient data (sync/extracts/), never under sync/reports/; every other report keeps the identifier guard.
_DOC_KEYS = {"format", "pack", "created_at", "queries"}
_BLOCKED = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|RENAME|COMMIT|ROLLBACK|SAVEPOINT|EXEC|EXECUTE"
    r"|BEGIN|DECLARE|CALL|INTO|LOCK|DBMS_\w+|UTL_\w+|SP_\w+|XP_\w+|OPENROWSET|OPENQUERY|OPENDATASOURCE)\b|@|\bQ'|(?<![\w:]):\w",
    re.IGNORECASE)
_IDENTIFYING = re.compile(
    r"(PID|PATIENT_?ID|PM_PATIENT_ID|PATIENT_?PROFILE_?ID|EHR_MRN|MRN|SSN|DOB|BIRTH_?DATE|DATE_?OF_?BIRTH|FIRST_?NAME"
    r"|LAST_?NAME|PATIENT_?NAME|SDID|PHONE\w*|ADDRESS\w*|E?MAIL)", re.IGNORECASE)


class PackError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Query:
    id: str
    source: str
    file: str
    sha256: str
    after_hours: bool
    max_rows: int
    origin: str
    heavy: bool = False
    kind: str = "report"
    patient_level: bool = False


@dataclass(frozen=True)
class Manifest:
    pack: str
    created_at: str
    queries: tuple[Query, ...]

    def query(self, report: str) -> Query:
        for q in self.queries:
            if q.id == report:
                return q
        raise PackError("REPORT_NOT_IN_PACK")


# ---------- signature ----------

def parse_key(text: str) -> bytes:
    try:
        key = bytes.fromhex(text)
    except (ValueError, TypeError):
        raise PackError("PACK_KEY_INVALID") from None
    if len(key) != KEY_BYTES:
        raise PackError("PACK_KEY_INVALID")
    return key


def _check_key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) != KEY_BYTES:
        raise PackError("PACK_KEY_INVALID")


def manifest_bytes(manifest: dict) -> bytes:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sign(key: bytes, data: bytes) -> str:
    _check_key(key)
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def verify(key: bytes, data: bytes, signature: str) -> bool:
    if not isinstance(signature, str) or not _SHA.fullmatch(signature):
        return False
    return hmac.compare_digest(sign(key, data), signature)


# ---------- manifest ----------

def is_pack_version(value: object) -> bool:
    return isinstance(value, str) and bool(_VERSION.fullmatch(value))


def is_report_id(value: object) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _query(raw: object) -> Query:
    if not isinstance(raw, dict) or not _ENTRY_KEYS <= set(raw) <= _ENTRY_KEYS | _OPTIONAL_KEYS:
        raise PackError("PACK_INVALID")
    if not isinstance(raw.get("heavy", False), bool):
        raise PackError("PACK_INVALID")
    if "kind" in raw and (raw["kind"] != "extract" or raw["source"] != "pm"):    # written only for a PM extract
        raise PackError("PACK_INVALID")
    if "patient_level" in raw and (raw["patient_level"] is not True or "kind" in raw):    # only as true, only on a report
        raise PackError("PACK_INVALID")
    ok = (is_report_id(raw["id"]) and raw["source"] in SOURCES and raw["file"] == f"{raw['id']}.sql"
          and isinstance(raw["sha256"], str) and _SHA.fullmatch(raw["sha256"]) and isinstance(raw["after_hours"], bool)
          and type(raw["max_rows"]) is int and 0 < raw["max_rows"] <= MAX_ROWS_LIMIT and isinstance(raw["origin"], str))
    if not ok:
        raise PackError("PACK_INVALID")
    return Query(raw["id"], raw["source"], raw["file"], raw["sha256"], raw["after_hours"], raw["max_rows"], raw["origin"],
                 raw.get("heavy", False), raw.get("kind", "report"), raw.get("patient_level", False))


def parse_manifest(data: bytes) -> Manifest:
    try:
        raw = json.loads(data)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise PackError("PACK_INVALID") from None
    if not isinstance(raw, dict) or set(raw) != _DOC_KEYS or raw["format"] != FORMAT or not is_pack_version(raw["pack"]):
        raise PackError("PACK_INVALID")
    if not isinstance(raw["created_at"], str) or not isinstance(raw["queries"], list) or not raw["queries"]:
        raise PackError("PACK_INVALID")
    queries = tuple(_query(q) for q in raw["queries"])
    if len({q.id for q in queries}) != len(queries):
        raise PackError("PACK_INVALID")
    return Manifest(raw["pack"], raw["created_at"], queries)


# ---------- read-only SQL ----------

def _strip(sql: str) -> tuple[str, str]:
    """(sql without comments, same with string literals emptied to ''). Unterminated comment / string -> PackError."""
    keep, scan, i, n = [], [], 0, len(sql)
    while i < n:
        if sql[i] == "'":
            j = i + 1
            while j < n and not (sql[j] == "'" and (j + 1 >= n or sql[j + 1] != "'")):
                j += 2 if sql[j] == "'" else 1
            if j >= n:
                raise PackError("QUERY_NOT_READ_ONLY")
            keep.append(sql[i:j + 1]); scan.append("''"); i = j + 1
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            if j < 0:
                raise PackError("QUERY_NOT_READ_ONLY")
            if sql.startswith("/*+", i):            # optimizer hint: kept for the database, not scanned
                keep.append(sql[i:j + 2])
            scan.append(" "); i = j + 2
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
        else:
            keep.append(sql[i]); scan.append(sql[i]); i += 1
    return "".join(keep), "".join(scan)


def check_read_only(sql: str) -> str:
    """The statement to run (comments removed except hints, trailing ';' dropped) when sql is exactly one SELECT / WITH
    statement with no write, PL/SQL, database link, package call or bind variable; otherwise PackError."""
    keep, scan = _strip(sql if isinstance(sql, str) else "")
    keep, scan = keep.strip(), scan.strip()
    if scan.endswith(";"):
        keep, scan = keep.rstrip()[:-1].rstrip(), scan[:-1].rstrip()
    first = scan.split(None, 1)[0].upper() if scan else ""
    if first not in ("SELECT", "WITH") or ";" in scan or _BLOCKED.search(scan):
        raise PackError("QUERY_NOT_READ_ONLY")
    return keep


def identifying_columns(columns: list[str]) -> list[str]:
    """Output column names that would identify a patient: a shareable report must have none."""
    return [c for c in columns if _IDENTIFYING.fullmatch(str(c).strip())]
