"""A run's control files in S3 (the agent's patient list, a delta's changed EHR ids) and the refusal a bootstrap result
gets when one of them is unusable - shared by bootstrap.py, delta_runs.py and loads.py.

    rows = parse_patients(gz_bytes)                     # PatientListError(code) on a malformed file
    patients_key("acme", "R20261123120000")             # acme/sync/R20261123120000/batches/run/control/patients.csv.gz
Errors carry a code and a line number only."""
from __future__ import annotations

import csv
import gzip
import io
import re
import zlib
from dataclasses import dataclass

from oregon_sync.common import keys

RUN_BATCH = "run"  # batch component of run-level control files (the agent's handlers.RUN_BATCH)
PATIENTS = "patients.csv.gz"
CHANGED_IDS = "changed_ehr_ids.csv.gz"  # the changed EHR PM PatientIds of a delta run (the agent's, or written from inline)
PATIENT_HEADER = ["patient_profile_id", "patient_id", "included"]
_PROFILE_ID = re.compile(r"[0-9]{1,18}")
PM_PATIENT_ID = re.compile(r"[A-Za-z0-9-]{1,20}")  # the agent's rule for a PM PatientId parameter (extract_ehr, attachments)


class PatientListError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


class ResultRefused(Exception):
    """A bootstrap result that cannot be used: the command is re-sent with a new id (bootstrap.Bootstrap._retry)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PatientRow:
    patient_profile_id: int
    patient_id: str  # PM PatientId; blank when the patient has none
    included: bool


def normal_pm_id(value: str) -> str:
    """The one normalisation of a PM PatientId compared or sent anywhere (export, clinical, documents, EHR ids, commands)."""
    return value.strip()


def sendable_pm_id(value: str | None) -> str | None:
    """The normalised PM PatientId when the agent accepts it as a parameter; None when blank or unusable."""
    pm = normal_pm_id(value or "")
    return pm if PM_PATIENT_ID.fullmatch(pm) else None


def invalid_pm_ids(rows: list[PatientRow]) -> int:
    """Listed patients whose (non-blank) PM PatientId cannot be sent: their EHR data and attachments are not extracted."""
    return sum(1 for r in rows if normal_pm_id(r.patient_id) and sendable_pm_id(r.patient_id) is None)


def patients_key(client: str, run_id: str) -> str:
    return keys.part_key(client, run_id, RUN_BATCH, "control", PATIENTS)


def changed_key(client: str, run_id: str) -> str:
    return keys.part_key(client, run_id, RUN_BATCH, "control", CHANGED_IDS)


def parse_patients(data: bytes) -> list[PatientRow]:
    """The agent's patients.csv.gz: strict header, one row per patient. Errors carry a code and a line number only."""
    try:
        text = gzip.decompress(data).decode("utf-8")
    except (OSError, EOFError, zlib.error, UnicodeDecodeError) as exc:
        raise PatientListError("BAD_GZIP") from exc
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        if next(reader, None) != PATIENT_HEADER:
            raise PatientListError("BAD_HEADER")
        rows: dict[int, PatientRow] = {}
        for row in reader:
            if len(row) != 3 or not _PROFILE_ID.fullmatch(row[0]) or row[2] not in ("0", "1"):
                raise PatientListError("BAD_ROW", f"line {reader.line_num}")
            if int(row[0]) in rows:
                raise PatientListError("DUPLICATE_ID", f"line {reader.line_num}")
            rows[int(row[0])] = PatientRow(int(row[0]), row[1], row[2] == "1")
    except csv.Error as exc:
        raise PatientListError("BAD_ROW", f"line {reader.line_num}") from exc
    return list(rows.values())
