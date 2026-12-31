"""Messages exchanged over SQS between the agent (client machine) and the controller (AWS ECS): Commands go one way,
Results the other. Messages are small JSON and can never carry patient data: ids, counts, S3 keys, hashes and
machine reason codes only; free text is rejected both when encoding and decoding.

    body = encode(Command("c1", "run1", "ping", {}, "2026-11-23T00:00:00Z"))   # compact, sorted-key JSON
    cmd = decode_command(body)                                                  # raises ProtocolError(code) if invalid
ProtocolError messages hold only the code and the field name, never the offending value."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field

PROTOCOL_VERSION = 1
KINDS = (
    "ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark", "changed_ehr", "extract_pm", "extract_ehr",
    "extract_attachments", "run_report", "update_agent", "extract_documents", "extract_pm_files",
    "extract_ehr_images", "extract_note_text", "run_extract",
    "encounter_run",                                     # 3.5.0: start / status / pause / resume / cancel of the saved job
)
RESULT_KINDS = KINDS + ("unknown",)  # a rejected command may carry a kind we do not know
REASONS = (
    "REQUIRED_BLANK", "ID_SCIENTIFIC_NOTATION", "DUPLICATE_DOCUMENT_ID", "PATH_OUTSIDE_ROOT", "NAME_PATH_MISMATCH",
    "FILE_MISSING", "FILE_EMPTY", "FILE_LOCKED", "FILE_TOO_LARGE", "UPLOAD_FAILED", "MANIFEST_CHANGED", "QUERY_FAILED",
    "OUTSIDE_WINDOW", "BAD_PARAMS",
    # extract_documents: attached files checked against athena's Documents limits (agent/sources/document_files.py)
    "FILE_REF_NOT_SUPPORTED", "UNSUPPORTED_FORMAT", "OVER_SIZE_LIMIT", "OVER_PAGE_LIMIT", "PAGE_COUNT_UNREADABLE",
    "FILE_READ_TIMEOUT", "ROOT_UNAVAILABLE", "DOCUMENT_KEY_INVALID", "DISK_LOW",
    # extract_pm_files: a PM file shorter than the size the database reports for it; (3.11.0) its gzip storage is damaged
    "SIZE_MISMATCH", "FILE_UNZIP_FAILED",
    # extract_note_text (2.7.0): a requested document that is not this batch's, not signed or not the practice's; no text
    "NOT_IN_SCOPE", "NOTE_EMPTY",
    # extract_note_text (3.1.0): the print fields (home phone, provider, signatures) of a note could not be read
    "NOTE_PRINT_FAILED",
    # extract_note_text with pdf=true (3.4.0): the encounter PDF could not be built; a font it needs is not on the machine
    "PDF_RENDER_FAILED", "PDF_FONT_MISSING",
    # extract_note_text with pdf=true (3.12.0): an XML note that is not a readable HL7 CDA document; a CDA holding a non-XML body
    "XML_UNREADABLE", "NON_XML_BODY",
    # (3.12.2): a character of the XML note would not be printed - no PDF rather than a short one
    "XML_TEXT_INCOMPLETE",
    # encounter_run (3.5.0): another run is open; there is none; nothing to do; a note listed under two patients
    "JOB_OPEN", "NO_JOB", "NO_PATIENTS", "DOCUMENT_TWO_PATIENTS",
)
STATUSES = ("ok", "partial", "failed")
MAX_BODY_BYTES = 240 * 1024
_CODE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


class ProtocolError(ValueError):
    def __init__(self, code: str, field_name: str = ""):
        super().__init__(f"{code}: {field_name}" if field_name else code)
        self.code = code


@dataclass(frozen=True)
class Command:
    command_id: str
    run_id: str
    kind: str
    params: dict
    issued_at: str
    version: int = 1


@dataclass(frozen=True)
class Artifact:
    s3_key: str
    sha256: str
    size: int
    rows: int


@dataclass(frozen=True)
class Item:
    ref: str  # document id or table name; never a patient name
    status: str
    reason: str | None = None


@dataclass(frozen=True)
class Result:
    command_id: str
    run_id: str
    kind: str
    status: str  # ok | partial | failed
    counts: dict[str, int]
    artifacts: tuple[Artifact, ...] = ()
    items: tuple[Item, ...] = ()
    data: dict = field(default_factory=dict)  # small machine values only (watermarks, id lists <= 5,000)
    error_code: str | None = None
    finished_at: str = ""


def _typed(wire: dict, name: str, kind: type) -> object:
    value = wire.get(name)
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ProtocolError("MISSING_FIELD", name)
    return value


def _check_header(wire: dict, kinds: tuple[str, ...]) -> None:
    if _typed(wire, "version", int) != PROTOCOL_VERSION:
        raise ProtocolError("BAD_VERSION", "version")
    if _typed(wire, "kind", str) not in kinds:
        raise ProtocolError("UNKNOWN_KIND", "kind")


def _check_code(value: object, name: str, allow_none: bool, reasons_only: bool) -> None:
    """Machine codes only: a REASONS member or, unless reasons_only, an identifier-shaped code (e.g. an exception class)."""
    if value is None and allow_none:
        return
    if not isinstance(value, str):
        raise ProtocolError("MISSING_FIELD", name)
    if value not in REASONS and (reasons_only or not _CODE.fullmatch(value)):
        raise ProtocolError("BAD_REASON", name)


def _check_command(wire: dict) -> None:
    _check_header(wire, KINDS)
    for name in ("command_id", "run_id", "issued_at"):
        _typed(wire, name, str)
    _typed(wire, "params", dict)


def _check_result(wire: dict) -> None:
    _check_header(wire, RESULT_KINDS)
    for name in ("command_id", "run_id", "finished_at"):
        _typed(wire, name, str)
    if _typed(wire, "status", str) not in STATUSES:
        raise ProtocolError("BAD_REASON", "status")
    for count in _typed(wire, "counts", dict).values():
        if not isinstance(count, int) or isinstance(count, bool):
            raise ProtocolError("MISSING_FIELD", "counts")
    _typed(wire, "data", dict)
    _check_code(wire.get("error_code"), "error_code", allow_none=True, reasons_only=False)
    for art in _typed(wire, "artifacts", list):
        if not isinstance(art, dict):
            raise ProtocolError("MISSING_FIELD", "artifacts")
        for name in ("s3_key", "sha256"):
            _typed(art, name, str)
        for name in ("size", "rows"):
            _typed(art, name, int)
    for item in _typed(wire, "items", list):
        if not isinstance(item, dict):
            raise ProtocolError("MISSING_FIELD", "items")
        _typed(item, "ref", str)
        _check_code(item.get("status"), "status", allow_none=False, reasons_only=False)
        _check_code(item.get("reason"), "reason", allow_none=True, reasons_only=True)


def _check_size(body: str) -> None:
    if len(body.encode("utf-8")) > MAX_BODY_BYTES:
        raise ProtocolError("TOO_LARGE", "body")


def encode(msg: Command | Result) -> str:
    wire = asdict(msg)
    if isinstance(msg, Result):
        wire["version"] = PROTOCOL_VERSION
    body = json.dumps(wire, sort_keys=True, separators=(",", ":"))
    (_check_result if isinstance(msg, Result) else _check_command)(json.loads(body))  # same rules as decode (tuples -> lists)
    _check_size(body)
    return body


def _load(body: str) -> dict:
    _check_size(body)
    try:
        wire = json.loads(body)
    except (ValueError, RecursionError) as exc:  # RecursionError: absurdly nested body
        raise ProtocolError("BAD_JSON", "body") from exc
    if not isinstance(wire, dict):
        raise ProtocolError("BAD_JSON", "body")
    return wire


def decode_command(body: str) -> Command:
    wire = _load(body)
    _check_command(wire)
    return Command(wire["command_id"], wire["run_id"], wire["kind"], wire["params"], wire["issued_at"], wire["version"])


def decode_result(body: str) -> Result:
    wire = _load(body)
    _check_result(wire)
    return Result(
        command_id=wire["command_id"], run_id=wire["run_id"], kind=wire["kind"], status=wire["status"], counts=wire["counts"],
        artifacts=tuple(Artifact(a["s3_key"], a["sha256"], a["size"], a["rows"]) for a in wire["artifacts"]),
        items=tuple(Item(i["ref"], i["status"], i.get("reason")) for i in wire["items"]),
        data=wire["data"], error_code=wire.get("error_code"), finished_at=wire["finished_at"],
    )
