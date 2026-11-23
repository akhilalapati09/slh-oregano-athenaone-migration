"""Change capture of a delta cycle (Phase 2): which patients changed in the old system since the last load. Pure and
streaming: the PM side merge-joins two snapshots of a table (the agent's <Table>.snapshot.csv.gz files, sorted by
(pk, patient_profile_id)) in one pass with O(1) memory; the EHR side moves a watermark and screens the changed-id list.

    with open_old("Appointments") as old, open_new("Appointments") as new:      # caller-opened binary streams
        table = diff_table("Appointments", read_snapshot(old), read_snapshot(new))   # TableDiff(added=.., patients=..)
    pm_diff = diff_snapshot([("Appointments", read_snapshot(old), read_snapshot(new)), ...])
    since = since_for(watermark)                                   # the changed_ehr command's since (watermark - 1 h)
    ids = changed_ids(result.data["pm_patient_ids"])               # or read_changed_ids(stream) for the artifact
    touched = touched_patients(pm_diff, ids.ids, pm_index)         # PM PatientId -> PatientProfileId
    watermark = next_watermark(watermark, result.data["ehr_watermark"])   # never moves backwards
    fresh = new_patients(previous_index, current_profile_ids)      # NEW patients only (Clientrecordnumber file)

A deleted line touches the patient of the OLD line, so a removed row, or a row that moved from patient A to patient B,
touches every patient involved. Errors are DeltaError(code) with a line number at most: never a cell value or an id."""
from __future__ import annotations

import csv
import gzip
import io
import re
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import BinaryIO

from oregon_sync.controller.controlfiles import PM_PATIENT_ID

SnapshotRow = tuple[int, int, str]  # (pk, patient_profile_id, row_hash) of one table
SNAPSHOT_HEADER = ["pk", "patient_profile_id", "row_hash"]  # the agent's pm.SNAPSHOT_HEADER
CHANGED_IDS_HEADER = ["pm_patient_id"]  # the agent's changed_ehr_ids.csv.gz
WATERMARK_FORMAT = "%Y-%m-%dT%H:%M:%S"  # the agent's EhrSource.server_time() format
OVERLAP_S = 3600
_KEY = re.compile(r"[0-9]{1,18}")
_ROW_HASH = re.compile(r"[0-9a-f]{64}")
_WATERMARK = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
_EHR_ID = PM_PATIENT_ID
_GZIP_ERRORS = (OSError, EOFError, zlib.error, UnicodeDecodeError)


class DeltaError(ValueError):
    def __init__(self, code: str, line: int | None = None, table: str = ""):
        super().__init__(code + (f" table={table}" if table else "") + (f" line={line}" if line is not None else ""))
        self.code = code
        self.line = line
        self.table = table


@dataclass(frozen=True)
class TableDiff:
    table: str
    added: int
    changed: int
    deleted: int
    unchanged: int
    patients: frozenset[int]  # owners on every added, changed or deleted line (deleted: the old line's owner)


@dataclass(frozen=True)
class SnapshotDiff:
    tables: tuple[TableDiff, ...]
    patients: frozenset[int]


@dataclass(frozen=True)
class ChangedIds:
    ids: tuple[str, ...]  # valid PM PatientIds as reported (duplicates kept)
    invalid: int          # entries that failed the id rule: counted, never echoed


@dataclass(frozen=True)
class TouchedPatients:
    patients: frozenset[int]  # PM-touched | EHR-touched known in the PM index
    unknown_ehr_ids: int      # distinct EHR ids with no PM patient
    from_pm: int
    from_ehr: int
    both: int


# ---- PM snapshot ----------------------------------------------------------------------------------------------------------

@contextmanager
def _csv_rows(stream: BinaryIO) -> Iterator[Iterator[list[str]]]:
    """csv reader over a gzip UTF-8 stream; the caller's stream stays open. Decoding failures become BAD_GZIP."""
    try:
        with gzip.GzipFile(fileobj=stream, mode="rb") as gz, io.TextIOWrapper(gz, encoding="utf-8", newline="") as text:
            yield csv.reader(text)
    except _GZIP_ERRORS as exc:
        raise DeltaError("BAD_GZIP") from exc


def read_snapshot(stream: BinaryIO) -> Iterator[SnapshotRow]:
    """Rows of one agent snapshot file, lazily, in strictly increasing (pk, patient_profile_id) order (enforced)."""
    with _csv_rows(stream) as reader:
        try:
            if next(reader, None) != SNAPSHOT_HEADER:
                raise DeltaError("BAD_SNAPSHOT_HEADER", 1)
            last: tuple[int, int] | None = None
            for cells in reader:
                if len(cells) != 3 or not (_KEY.fullmatch(cells[0]) and _KEY.fullmatch(cells[1])
                                           and _ROW_HASH.fullmatch(cells[2])):
                    raise DeltaError("BAD_SNAPSHOT_ROW", reader.line_num)
                key = (int(cells[0]), int(cells[1]))
                if last is not None and key <= last:
                    raise DeltaError("SNAPSHOT_NOT_SORTED", reader.line_num)
                last = key
                yield key[0], key[1], cells[2]
        except csv.Error as exc:
            raise DeltaError("BAD_SNAPSHOT_ROW", reader.line_num) from exc


def _ordered(table: str, rows: Iterable[SnapshotRow]) -> Iterator[SnapshotRow]:
    """The rows unchanged, failing on the first key that does not increase: the merge-join is wrong on unsorted input."""
    last: tuple[int, int] | None = None
    for row in rows:
        key = (row[0], row[1])
        if last is not None and key <= last:
            raise DeltaError("SNAPSHOT_NOT_SORTED", table=table)
        last = key
        yield row


def diff_table(table: str, old: Iterable[SnapshotRow], new: Iterable[SnapshotRow],
               on_change: Callable[[str, int, int], None] | None = None) -> TableDiff:
    """One merge-join pass over two sorted snapshots of `table` on (pk, patient_profile_id). on_change(kind, pk, patient)
    is called per added, changed or deleted line as the join reaches it."""
    counts = {"added": 0, "changed": 0, "deleted": 0, "unchanged": 0}
    patients: set[int] = set()

    def record(kind: str, row: SnapshotRow) -> None:
        counts[kind] += 1
        patients.add(row[1])
        if on_change is not None:
            on_change(kind, row[0], row[1])

    old_rows, new_rows = _ordered(table, old), _ordered(table, new)
    o, n = next(old_rows, None), next(new_rows, None)
    while o is not None or n is not None:
        if n is None or (o is not None and o[:2] < n[:2]):
            record("deleted", o)
            o = next(old_rows, None)
        elif o is None or n[:2] < o[:2]:
            record("added", n)
            n = next(new_rows, None)
        else:
            if o[2] == n[2]:
                counts["unchanged"] += 1
            else:
                record("changed", n)
            o, n = next(old_rows, None), next(new_rows, None)
    return TableDiff(table, counts["added"], counts["changed"], counts["deleted"], counts["unchanged"], frozenset(patients))


def diff_snapshot(pairs: Iterable[tuple[str, Iterable[SnapshotRow], Iterable[SnapshotRow]]]) -> SnapshotDiff:
    """diff_table per (table, old rows, new rows); a table missing on one side is passed with an empty iterable."""
    tables: list[TableDiff] = []
    for table, old, new in pairs:
        if any(t.table == table for t in tables):
            raise DeltaError("DUPLICATE_TABLE", table=table)
        tables.append(diff_table(table, old, new))
    return SnapshotDiff(tuple(tables), frozenset().union(*(t.patients for t in tables)))


# ---- EHR watermark and changed ids --------------------------------------------------------------------------------------

def _mark(value: object) -> datetime:
    if not isinstance(value, str) or not _WATERMARK.fullmatch(value):
        raise DeltaError("BAD_WATERMARK")
    try:
        return datetime.strptime(value, WATERMARK_FORMAT)
    except ValueError:
        raise DeltaError("BAD_WATERMARK") from None


def next_watermark(old: str | None, agent_mark: str) -> str:
    """The later of the stored watermark and the agent's mark: a clock that steps back never moves it backwards."""
    new = _mark(agent_mark)
    return agent_mark if old is None or new > _mark(old) else old


def since_for(watermark: str, overlap_s: int = OVERLAP_S) -> str:
    """The changed_ehr command's since: the watermark minus the overlap, so consecutive windows never leave a gap."""
    if type(overlap_s) is not int or overlap_s < 0:
        raise DeltaError("BAD_OVERLAP")
    try:
        return (_mark(watermark) - timedelta(seconds=overlap_s)).isoformat(timespec="seconds")
    except OverflowError:
        raise DeltaError("BAD_WATERMARK") from None


def changed_ids(values: Iterable[object]) -> ChangedIds:
    """The valid PM PatientIds of a changed_ehr answer (inline list); anything else is counted as invalid."""
    valid: list[str] = []
    invalid = 0
    for value in values:
        if isinstance(value, str) and _EHR_ID.fullmatch(value):
            valid.append(value)
        else:
            invalid += 1
    return ChangedIds(tuple(valid), invalid)


def read_changed_ids(stream: BinaryIO) -> ChangedIds:
    """The agent's changed_ehr_ids.csv.gz (strict header); a line that is not exactly one valid id is counted as invalid."""
    with _csv_rows(stream) as reader:
        try:
            if next(reader, None) != CHANGED_IDS_HEADER:
                raise DeltaError("BAD_IDS_HEADER", 1)
            return changed_ids(cells[0] if len(cells) == 1 else None for cells in reader)
        except csv.Error as exc:
            raise DeltaError("BAD_IDS_ROW", reader.line_num) from exc


# ---- touched and new patients -------------------------------------------------------------------------------------------

def touched_patients(pm_diff: SnapshotDiff, ehr_ids: Iterable[str], pm_index: Mapping[str, int]) -> TouchedPatients:
    """Patients to re-extract: every PM-touched patient plus the EHR-reported ones known in pm_index (PM PatientId ->
    PatientProfileId). Unknown EHR ids are counted (distinct), never listed."""
    distinct = set(ehr_ids)
    from_ehr = frozenset(pm_index[i] for i in distinct if i in pm_index)
    unknown = sum(1 for i in distinct if i not in pm_index)
    return TouchedPatients(pm_diff.patients | from_ehr, unknown, len(pm_diff.patients), len(from_ehr),
                           len(pm_diff.patients & from_ehr))


def new_patients(old_index: Mapping[str, int] | Iterable[int], new_ids: Iterable[int]) -> frozenset[int]:
    """PatientProfileIds in the new patient list but not in the previous one (a PM index or a plain id list)."""
    old = set(old_index.values()) if isinstance(old_index, Mapping) else set(old_index)
    return frozenset(new_ids) - old
