"""S3 key builders shared by the agent and the controller. Keys are built only from validated ids, never from patient data
or file names found on the client machine, so a key cannot carry PHI.

    keys.part_key("acme", "run1", "b0001", "pm", "part-0001.csv.gz")  ->  "acme/sync/run1/batches/b0001/pm/part-0001.csv.gz"
    keys.document_key("acme", sha256, ".PDF")                         ->  "acme/sync/documents/<sha256[:2]>/<sha256>.pdf"
A component that is not an id (path separator, space, comma, ...) raises ValueError."""
from __future__ import annotations

import re

SOURCES = ("pm", "ehr", "attachments", "control")
_ID = re.compile(r"[A-Za-z0-9_.-]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SUFFIX = re.compile(r"(\.[A-Za-z0-9]+)?")


def _check(value: str, pattern: re.Pattern[str], what: str) -> str:
    if not pattern.fullmatch(value) or value in (".", ".."):
        raise ValueError(f"invalid {what}")
    return value


def _id(value: str, what: str) -> str:
    return _check(value, _ID, what)


def is_id(value: object) -> bool:
    """True when value is usable as one key component (letters, digits, '_', '.', '-'; not '.' or '..')."""
    return isinstance(value, str) and bool(_ID.fullmatch(value)) and value not in (".", "..")


def batch_prefix(client: str, run_id: str, batch_id: str) -> str:
    return f"{_id(client, 'client')}/sync/{_id(run_id, 'run_id')}/batches/{_id(batch_id, 'batch_id')}/"


def part_key(client: str, run_id: str, batch_id: str, source: str, name: str) -> str:
    if source not in SOURCES:
        raise ValueError("invalid source")
    return batch_prefix(client, run_id, batch_id) + f"{source}/{_id(name, 'name')}"


def snapshot_key(client: str, run_id: str, table: str) -> str:
    return f"{_id(client, 'client')}/sync/{_id(run_id, 'run_id')}/snapshots/{_id(table, 'table')}.csv.gz"


def document_key(client: str, sha256: str, suffix: str) -> str:
    """Content-addressed, shared across runs."""
    sha = _check(sha256, _SHA256, "sha256")
    return f"{_id(client, 'client')}/sync/documents/{sha[:2]}/{sha}{_check(suffix, _SUFFIX, 'suffix').lower()}"
