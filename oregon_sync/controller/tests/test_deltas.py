"""Unit tests for oregon_sync/controller/deltas.py: the PM snapshot merge-join diff, the EHR watermark and the touched-patient
set of a delta cycle. Synthetic data only; no network. The round trip uses the agent's real snapshot writer on a fake cursor.
   py -m pytest oregon_sync/controller/tests/test_deltas.py -q"""
from __future__ import annotations

import gzip
import io
import random
from datetime import datetime, timedelta

import pytest

from oregon_sync.controller import deltas
from oregon_sync.controller.deltas import (ChangedIds, DeltaError, SnapshotDiff, TableDiff, TouchedPatients, changed_ids,
                                           diff_snapshot, diff_table, new_patients, next_watermark, read_changed_ids,
                                           read_snapshot, since_for, touched_patients)

H1, H2, H3 = "1" * 64, "2" * 64, "3" * 64
HEADER = "pk,patient_profile_id,row_hash"


def _gz(lines: list[str]) -> io.BytesIO:
    return io.BytesIO(gzip.compress(("".join(f"{line}\n" for line in lines)).encode("utf-8"), mtime=0))


def _events(table, old, new):
    seen: list[tuple[str, int, int]] = []
    result = diff_table(table, old, new, on_change=lambda kind, pk, pid: seen.append((kind, pk, pid)))
    return result, seen


# ---- diff_table ---------------------------------------------------------------------------------------------------------------

def test_added_changed_deleted_detected():
    old = [(1, 10, H1), (2, 10, H1), (3, 11, H1), (5, 12, H1)]
    new = [(1, 10, H1), (2, 10, H2), (4, 13, H1), (5, 12, H1)]
    result, seen = _events("PatientVisit", old, new)
    assert result == TableDiff("PatientVisit", added=1, changed=1, deleted=1, unchanged=2, patients=frozenset({10, 11, 13}))
    assert seen == [("changed", 2, 10), ("deleted", 3, 11), ("added", 4, 13)]


def test_child_row_change_touches_parent_patient():
    """Ownership is resolved by the agent: a PatientVisitDiags line carries its visit's PatientProfileId."""
    old = [(900, 42, H1), (901, 43, H1)]
    new = [(900, 42, H2), (901, 43, H1)]
    result = diff_table("PatientVisitDiags", old, new)
    assert result.patients == frozenset({42}) and result.changed == 1 and result.unchanged == 1


def test_identical_snapshots_touch_nobody():
    rows = [(1, 10, H1), (1, 11, H1), (2, 10, H2)]
    result = diff_table("Guarantor", rows, list(rows))
    assert result == TableDiff("Guarantor", 0, 0, 0, 3, frozenset())
    assert diff_table("Guarantor", [], []) == TableDiff("Guarantor", 0, 0, 0, 0, frozenset())


def test_shared_row_change_touches_every_owner():
    old = [(7, 10, H1), (7, 11, H1), (8, 12, H1)]
    new = [(7, 10, H2), (7, 11, H2), (8, 12, H1)]
    result = diff_table("Guarantor", old, new)
    assert result.patients == frozenset({10, 11}) and result.changed == 2


def test_row_moved_between_patients_touches_both():
    result, seen = _events("Appointments", [(5, 100, H1)], [(5, 200, H1)])
    assert result.patients == frozenset({100, 200})
    assert seen == [("deleted", 5, 100), ("added", 5, 200)]


def test_one_sided_table_is_all_added_or_all_deleted():
    rows = [(1, 10, H1), (2, 11, H1)]
    assert diff_table("Employer", [], rows) == TableDiff("Employer", 2, 0, 0, 0, frozenset({10, 11}))
    assert diff_table("Employer", rows, []) == TableDiff("Employer", 0, 0, 2, 0, frozenset({10, 11}))


@pytest.mark.parametrize("side", ["old", "new"])
def test_unsorted_rows_rejected_by_diff(side):
    sorted_rows, unsorted_rows = [(1, 10, H1), (2, 10, H1)], [(2, 10, H1), (1, 10, H1)]
    old, new = (unsorted_rows, sorted_rows) if side == "old" else (sorted_rows, unsorted_rows)
    with pytest.raises(DeltaError) as err:
        diff_table("PatientRace", old, new)
    assert err.value.code == "SNAPSHOT_NOT_SORTED" and "PatientRace" in str(err.value)


def test_diff_is_one_lazy_pass_over_both_sides():
    """Rows are pulled alternately as the join advances: neither side is materialised before the other is read."""
    pulled = {"old": 0, "new": 0}
    gap: list[int] = []

    def rows(side, n):
        for pk in range(n):
            pulled[side] += 1
            gap.append(abs(pulled["old"] - pulled["new"]))
            yield (pk, 1, H1 if side == "old" or pk % 3 else H2)

    result = diff_table("PatientVisit", rows("old", 1000), rows("new", 1000))
    assert pulled == {"old": 1000, "new": 1000} and max(gap) <= 1
    assert result.changed == 334 and result.unchanged == 666


def test_on_change_runs_while_streaming():
    pulled: list[int] = []
    calls: list[tuple[int, int]] = []

    def new_rows():
        for pk in range(5):
            pulled.append(pk)
            yield (pk, 1, H1)

    diff_table("PatientVisit", [], new_rows(), on_change=lambda kind, pk, pid: calls.append((pk, len(pulled))))
    assert calls == [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5)]  # row k reported before row k+1 is read


def _reference(old, new):
    """Dict-based reference diff: the obviously-correct, all-in-memory version."""
    o = {(pk, pid): h for pk, pid, h in old}
    n = {(pk, pid): h for pk, pid, h in new}
    events = sorted([("added", *k) for k in n.keys() - o.keys()] + [("deleted", *k) for k in o.keys() - n.keys()]
                    + [("changed", *k) for k in o.keys() & n.keys() if o[k] != n[k]])
    unchanged = sum(1 for k in o.keys() & n.keys() if o[k] == n[k])
    return events, unchanged


def test_diff_agrees_with_reference_on_random_snapshots():
    rng = random.Random(20261123)
    shapes = {"empty_old": 0, "empty_new": 0, "shared": 0}
    for case in range(300):
        keys = sorted({(rng.randrange(12), rng.randrange(1, 5)) for _ in range(rng.randrange(25))})
        old = [(pk, pid, rng.choice((H1, H2))) for pk, pid in keys if rng.random() < 0.7]
        new = [(pk, pid, rng.choice((H1, H2))) for pk, pid in keys if rng.random() < 0.7]
        if case % 10 == 0:
            old = []
        elif case % 10 == 1:
            new = []
        shapes["empty_old"] += not old
        shapes["empty_new"] += not new
        shapes["shared"] += len({pk for pk, _, _ in new}) < len(new)
        result, seen = _events("PatientInsurance", old, new)
        events, unchanged = _reference(old, new)
        assert sorted(seen) == events, case
        patients = {pid for _, _, pid in events}
        assert result == TableDiff("PatientInsurance", sum(e[0] == "added" for e in events),
                                   sum(e[0] == "changed" for e in events), sum(e[0] == "deleted" for e in events),
                                   unchanged, frozenset(patients)), case
    assert min(shapes.values()) >= 20, shapes


# ---- diff_snapshot ------------------------------------------------------------------------------------------------------------

def test_snapshot_diff_unions_table_patients():
    result = diff_snapshot([("PatientProfile", [(10, 10, H1)], [(10, 10, H2)]),
                            ("Appointments", [(1, 11, H1)], []),
                            ("PatientRace", [(3, 12, H1)], [(3, 12, H1)])])
    assert isinstance(result, SnapshotDiff)
    assert [t.table for t in result.tables] == ["PatientProfile", "Appointments", "PatientRace"]
    assert result.patients == frozenset({10, 11})


def test_snapshot_diff_rejects_a_table_given_twice():
    with pytest.raises(DeltaError) as err:
        diff_snapshot([("Guarantor", [], []), ("Guarantor", [], [])])
    assert err.value.code == "DUPLICATE_TABLE"


# ---- read_snapshot ------------------------------------------------------------------------------------------------------------

def test_read_snapshot_parses_typed_rows():
    rows = list(read_snapshot(_gz([HEADER, f"1,10,{H1}", f"1,11,{H1}", f"20,10,{H2}"])))
    assert rows == [(1, 10, H1), (1, 11, H1), (20, 10, H2)]


def test_read_snapshot_header_only_is_empty():
    assert list(read_snapshot(_gz([HEADER]))) == []


@pytest.mark.parametrize("lines", [[], ["pk,patient_profile_id"], ["PK,patient_profile_id,row_hash"],
                                   ["pk,patient_profile_id,row_hash,extra"]])
def test_read_snapshot_rejects_bad_header(lines):
    with pytest.raises(DeltaError) as err:
        list(read_snapshot(_gz(lines)))
    assert err.value.code == "BAD_SNAPSHOT_HEADER"


@pytest.mark.parametrize("bad", ["TESTPATIENT,10," + H1, "1,TESTPATIENT," + H1, "1,10,TESTPATIENT", "1,10",
                                 f"1,10,{H1},TESTPATIENT", "1,10," + "A" * 64, f"-1,10,{H1}", "1," + "9" * 19 + f",{H1}",
                                 ""])
def test_read_snapshot_bad_row_reports_line_without_value(bad):
    with pytest.raises(DeltaError) as err:
        list(read_snapshot(_gz([HEADER, f"1,10,{H1}", bad])))
    assert err.value.code == "BAD_SNAPSHOT_ROW" and err.value.line == 3
    assert str(err.value) == "BAD_SNAPSHOT_ROW line=3"


@pytest.mark.parametrize("second", [f"1,9,{H1}", f"1,10,{H2}", f"0,99,{H1}"])
def test_read_snapshot_rejects_unsorted_or_duplicate_keys(second):
    with pytest.raises(DeltaError) as err:
        list(read_snapshot(_gz([HEADER, f"1,10,{H1}", second])))
    assert err.value.code == "SNAPSHOT_NOT_SORTED" and err.value.line == 3


def test_read_snapshot_orders_keys_as_integers_not_text():
    assert [r[0] for r in read_snapshot(_gz([HEADER, f"9,1,{H1}", f"10,1,{H1}"]))] == [9, 10]


def test_read_snapshot_rejects_corrupt_gzip():
    data = gzip.compress(f"{HEADER}\n1,10,{H1}\n".encode())
    with pytest.raises(DeltaError) as err:
        list(read_snapshot(io.BytesIO(data[:-12])))
    assert err.value.code == "BAD_GZIP"


class CountingStream(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.bytes_read = 0

    def read(self, size=-1):
        chunk = super().read(size)
        self.bytes_read += len(chunk)
        return chunk

    def readinto(self, buffer):
        n = super().readinto(buffer)
        self.bytes_read += n
        return n


def test_read_snapshot_streams_without_reading_the_whole_file():
    rng = random.Random(7)
    lines = [HEADER] + [f"{pk},{pk},{rng.getrandbits(256):064x}" for pk in range(200_000)]
    stream = CountingStream(_gz(lines).getvalue())
    rows = read_snapshot(stream)
    assert next(rows) == (0, 0, lines[1].split(",")[2])
    assert stream.bytes_read < len(stream.getvalue()) // 4
    assert stream.closed is False


def test_read_snapshot_leaves_the_callers_stream_open():
    stream = _gz([HEADER, f"1,10,{H1}"])
    list(read_snapshot(stream))
    assert stream.closed is False


def test_agent_snapshot_file_round_trips(tmp_path):
    """The parser reads exactly what the agent's PmSource.snapshot writes (test-only import of the agent)."""
    from oregon_sync.agent.sources import pm

    rows_by_table = {t: [(1, 5, 1, "x"), (1, 6, 1, "x"), (2, 5, 2, None), (10, 5, 10, "y")] for t in pm.PM_TABLES}

    class Cursor:
        description = None

        def __init__(self):
            self._rows: list[tuple] = []

        def execute(self, sql, params=None):
            if sql.startswith("SET "):
                self.description, self._rows = None, []
                return
            table = next(t for t in pm.PM_TABLES if f"FROM [dbo].[{t}] t" in sql)
            self.description = [(n, None, None, None, None, None, None)
                                for n in ("OwnedRowId", "OwnerPatientProfileId", pm.PRIMARY_KEY[table], "Note")]
            self._rows = list(rows_by_table[table])

        def fetchmany(self, size):
            out, self._rows = self._rows[:size], self._rows[size:]
            return out

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    pm.PmSource(Connection).snapshot(tmp_path)
    for table in pm.PM_TABLES:
        with open(tmp_path / f"{table}.snapshot.csv.gz", "rb") as stream:
            parsed = list(read_snapshot(stream))
        assert parsed == [(pk, owner, pm.row_fingerprint(rest)) for pk, owner, *rest in rows_by_table[table]], table
    with open(tmp_path / "PatientVisit.snapshot.csv.gz", "rb") as old, open(tmp_path / "PatientVisit.snapshot.csv.gz",
                                                                            "rb") as new:
        assert diff_table("PatientVisit", read_snapshot(old), read_snapshot(new)).unchanged == 4


# ---- watermark ----------------------------------------------------------------------------------------------------------------

def test_watermark_never_moves_backwards():
    assert next_watermark(None, "2026-11-23T10:00:00") == "2026-11-23T10:00:00"
    assert next_watermark("2026-11-23T10:00:00", "2026-11-23T11:30:00") == "2026-11-23T11:30:00"
    assert next_watermark("2026-11-23T10:00:00", "2026-11-23T09:59:59") == "2026-11-23T10:00:00"
    assert next_watermark("2026-11-23T10:00:00", "2026-11-23T10:00:00") == "2026-11-23T10:00:00"
    assert next_watermark("2026-12-31T23:59:59", "2027-01-01T00:00:00") == "2027-01-01T00:00:00"


@pytest.mark.parametrize("bad", ["2026-11-23 10:00:00", "2026-11-23T10:00", "2026-11-23T10:00:00Z", "2026-02-30T10:00:00",
                                 "2026-11-23T24:00:00", "\uff12\uff10\uff12\uff16-11-23T10:00:00", "", None, 20261123])
def test_bad_watermark_rejected_without_echo(bad):
    calls = [lambda: next_watermark(None, bad), lambda: since_for(bad)]
    if bad is not None:                                           # None as the OLD watermark means "first cycle"
        calls.append(lambda: next_watermark(bad, "2026-11-23T10:00:00"))
    for call in calls:
        with pytest.raises(DeltaError) as err:
            call()
        assert err.value.code == "BAD_WATERMARK" and str(err.value) == "BAD_WATERMARK"


def test_since_is_watermark_minus_overlap():
    assert since_for("2026-11-23T00:30:00") == "2026-11-22T23:30:00"
    assert since_for("2026-11-23T00:30:00", overlap_s=0) == "2026-11-23T00:30:00"
    assert since_for("2026-11-23T00:30:00", overlap_s=90) == "2026-11-23T00:28:30"
    assert since_for("0999-01-01T02:00:00") == "0999-01-01T01:00:00"     # year stays four digits
    with pytest.raises(DeltaError) as err:
        since_for("0001-01-01T00:30:00")                                  # before the first representable instant
    assert err.value.code == "BAD_WATERMARK"


@pytest.mark.parametrize("bad", [-1, 1.5, True, "3600"])
def test_since_rejects_bad_overlap(bad):
    with pytest.raises(DeltaError) as err:
        since_for("2026-11-23T00:30:00", overlap_s=bad)
    assert err.value.code == "BAD_OVERLAP"


def test_overlap_does_not_double_send():
    """Three simulated cycles: each changed_ehr window is [since_for(watermark), agent mark]. No instant falls between two
    windows, the watermark is monotonic (even when the EHR clock steps back), and a patient reported by two overlapping
    windows appears once in the touched set. That the patient's rows then appear once in the athena delta is enforced later,
    by the output-row hash diff of the load builder (row_hash.py), not here."""
    start = datetime(2026, 11, 23, 8, 0, 0)
    fmt = "%Y-%m-%dT%H:%M:%S"
    agent_marks = [start + timedelta(hours=2), start + timedelta(hours=1, minutes=50), start + timedelta(hours=5)]
    changes = [(start + timedelta(minutes=m), pid) for m, pid in ((30, "PMA"), (115, "PMB"), (119, "PMC"), (250, "PMD"))]
    pm_index = {"PMA": 1, "PMB": 2, "PMC": 3, "PMD": 4}
    watermark, covered_until, reported = start.strftime(fmt), start, []
    for mark in agent_marks:
        since = datetime.strptime(since_for(watermark), fmt)
        assert since <= covered_until                             # no gap: the window starts inside what is covered
        covered_until = max(covered_until, mark)
        reported.extend(pid for at, pid in changes if since <= at <= mark)
        new_mark = next_watermark(watermark, mark.strftime(fmt))
        assert new_mark >= watermark
        watermark = new_mark
    assert watermark == agent_marks[2].strftime(fmt) == covered_until.strftime(fmt)
    assert reported.count("PMB") >= 2                             # seen in two overlapping windows ...
    touched = touched_patients(SnapshotDiff((), frozenset()), reported, pm_index)
    assert touched.patients == frozenset({1, 2, 3, 4}) and touched.from_ehr == 4  # ... touched once


# ---- changed EHR ids ----------------------------------------------------------------------------------------------------------

def test_read_changed_ids_counts_invalid_lines_without_echo():
    result = read_changed_ids(_gz(["pm_patient_id", "PM-001", "TEST PATIENT", "", "A" * 21, "PM-002,x", "PM-001", "7"]))
    assert result == ChangedIds(("PM-001", "PM-001", "7"), invalid=4)
    assert "TEST" not in repr(result)


@pytest.mark.parametrize("lines", [[], ["patient_id"], ["pm_patient_id,extra"]])
def test_read_changed_ids_rejects_bad_header(lines):
    with pytest.raises(DeltaError) as err:
        read_changed_ids(_gz(lines))
    assert err.value.code == "BAD_IDS_HEADER"


def test_read_changed_ids_rejects_corrupt_gzip():
    with pytest.raises(DeltaError) as err:
        read_changed_ids(io.BytesIO(b"not gzip"))
    assert err.value.code == "BAD_GZIP"


def test_changed_ids_screens_the_inline_list():
    assert changed_ids(["PM1", 5, None, "x y", "PM-2"]) == ChangedIds(("PM1", "PM-2"), invalid=3)


# ---- touched / new patients ---------------------------------------------------------------------------------------------------

def test_touched_patients_unions_pm_and_known_ehr_ids():
    pm_diff = diff_snapshot([("PatientProfile", [(1, 1, H1), (2, 2, H1)], [(1, 1, H2), (2, 2, H2)])])
    result = touched_patients(pm_diff, ["PM2", "PM3", "GHOST1", "GHOST1", "GHOST2"], {"PM1": 1, "PM2": 2, "PM3": 3})
    assert result == TouchedPatients(patients=frozenset({1, 2, 3}), unknown_ehr_ids=2, from_pm=2, from_ehr=2, both=1)


def test_touched_patients_with_nothing_changed():
    assert touched_patients(SnapshotDiff((), frozenset()), [], {"PM1": 1}) == TouchedPatients(frozenset(), 0, 0, 0, 0)


def test_obsolete_patient_not_resent_as_new():
    """A patient whose PatientProfile row changed (status became obsolete) is re-extracted - so the ETL can exclude it - but
    is not a NEW patient, because it was already in the previous patient list."""
    old_list = {"PM1": 1, "PM2": 2}
    pm_diff = diff_snapshot([("PatientProfile", [(1, 1, H1), (2, 2, H1)], [(1, 1, H1), (2, 2, H3), (3, 3, H1)])])
    touched = touched_patients(pm_diff, [], {**old_list, "PM3": 3})
    assert 2 in touched.patients
    fresh = new_patients(old_list, [1, 2, 3])
    assert fresh == frozenset({3}) and 2 not in fresh


def test_new_patients_accepts_a_previous_id_list():
    assert new_patients([1, 2], iter([2, 3, 4, 3])) == frozenset({3, 4})
    assert new_patients({}, [5]) == frozenset({5})
    assert new_patients([1], []) == frozenset()


def test_module_has_no_agent_import():
    with open(deltas.__file__, encoding="utf-8") as module:
        assert "oregon_sync.agent" not in module.read()
