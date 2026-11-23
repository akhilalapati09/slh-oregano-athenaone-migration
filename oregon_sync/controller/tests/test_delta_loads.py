"""Unit tests for oregon_sync/controller/delta_loads.py: the Phase 2 delta load against the baseline load (the last_load
mark), built over the in-memory fakes: the baseline L001 is a real full load (loads.build_full_load). Synthetic data only
(TESTPATIENT, 01/15/1970); no network.   py -m pytest oregon_sync/controller/tests/test_delta_loads.py -q"""
from __future__ import annotations

import dataclasses
import gzip
import json
import logging

import pytest

from oregon_sync.common import keys
from oregon_sync.controller import delta_loads, loads, row_hash, stages
from oregon_sync.controller.items import Batch, Run
from oregon_sync.controller.stages import StageContext
from oregon_sync.controller.tests import test_loads as full
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, FakeBox

DELTA = "R20261124120000"
L1, L2 = f"{CLIENT}/athena-loads/L001/", f"{CLIENT}/athena-loads/L002/"
APPT = ["Last Name", "DOB", "Department", "Provider Name", "Appointment Date", "Start Time", "Appointment Cancel Reason",
        "Client Record Number", "Appointment Record Number 1"]
FUTURE = [["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "12/01/2026", "09:00", "", "PMX900101", "5001"]]
HISTORY = [["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "01/15/2026", "09:00", "", "PMX900101", "5002"],
           ["TESTPATIENT", "01/15/1970", "NEURO", "DOC B", "02/15/2026", "10:00", "", "PMX900102", "5003"]]


def export(env, etl_run: int, **files) -> None:
    """ETL run etl_run: test_loads' export for the four run patients, with appointment ids, and `files` replaced."""
    full.put_export(env, etl_run=etl_run)
    prefix = f"{CLIENT}/extracts/run_{etl_run}/"
    tables = {"appointment_future": (APPT, FUTURE), "appointment_history": (APPT, HISTORY)}
    for name, value in files.items():
        tables[name] = value
    for name, (header, rows) in tables.items():
        env.objects.put(f"{prefix}{name}.csv", full.csv_bytes(header, rows))


def read(env, key: str) -> list[list[str]]:
    return full.read_csv(env.objects.data[key])


def table(env, name: str, etl_run: int = 7) -> tuple[list[str], list[list[str]]]:
    rows = read(env, f"{CLIENT}/extracts/run_{etl_run}/{name}.csv")
    return rows[0], rows[1:]


@pytest.fixture
def ctx(env):
    return StageContext(env.state, env.objects, FakeBox(), env.clock, CLIENT, BUCKET, logging.getLogger("test.delta"))


@pytest.fixture
def baseline(env, ctx):
    """L001: the migration's full load from ETL run 7 (problems 5100, 5101 / 5200-5202), approved: the last_load mark."""
    full.put_batches(env)
    export(env, 7)
    load = loads.build_full_load(ctx, full.building())
    assert load.keys["appointment_future.csv"] == ("Appointment Record Number 1",) and load.balanced
    env.state.marks["last_load"] = "L001"
    return load


def delta_run(env, problems=None, run_id: str = DELTA, load_id: str = "L002", etl_run: int = 8, parts=None) -> Run:
    """A delta run (default DELTA, load L002, ETL run 8) with one batch whose EHR problems are `problems` (default: 5100
    unchanged), or with `parts` (batch id -> raw EHR_S01_problems.csv.gz bytes)."""
    rows = problems if problems is not None else [full.problem_rows(1, 100)[0]]
    parts = parts if parts is not None else {"B0001": full.gz(full.PROBLEMS, rows)}
    for n, (batch_id, data) in enumerate(sorted(parts.items()), start=1):
        batch = Batch(run_id, batch_id, (900100 + n,), {"pm": "verified", "ehr": "verified"}, {}, {"pm": "c1", "ehr": "c2"},
                      {}, 4, 1700000000.0, 0, full.COUNTS)
        env.state.batch_map[(run_id, batch_id)] = batch
        env.objects.put(keys.part_key(CLIENT, run_id, batch_id, "ehr", "EHR_S01_problems.csv.gz"), data)
    return Run(run_id, "delta", "building", load_id, "2026-11-24T12:00:00Z", 6, etl_run=etl_run, touched={"patients": 1})


def recon(env) -> dict:
    return json.loads(env.objects.data[L2 + "reconciliation.json"])


def l2_files(env) -> list[str]:
    return sorted(k.removeprefix(L2) for k in env.objects.keys(L2))


# ---- the Review Focus cases -----------------------------------------------------------------------------------------------

def test_rescheduled_appointment_is_one_update_row(env, ctx, baseline):
    moved = [HISTORY[0][:4] + ["01/22/2026", "14:00"] + HISTORY[0][6:], HISTORY[1]]   # 5002: new date and time
    export(env, 8, appointment_history=(APPT, moved))
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    assert read(env, L2 + "appointment_history.csv") == [APPT, moved[0]]
    assert "appointment_cancel.csv" not in load.files and "appointment_future.csv" not in load.files
    appointments = recon(env)["appointments"]
    counts = (appointments["added"], appointments["changed"], appointments["deleted"], appointments["cancellations"])
    assert counts == (0, 1, 0, 0)
    assert load.status == "awaiting_approval" and load.balanced is True


def test_deleted_appointment_sent_as_cancellation(env, ctx, baseline):
    export(env, 8, appointment_history=(APPT, HISTORY[:1]))                          # 5003 deleted in PM
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    cancelled = HISTORY[1][:6] + ["deleted in source"] + HISTORY[1][7:]
    assert read(env, L2 + "appointment_cancel.csv") == [APPT, cancelled]
    assert load.files["appointment_cancel.csv"] == 1 and recon(env)["appointments"]["deleted"] == 1
    assert load.balanced is True


def test_crn_delta_new_patients_only(env, ctx, baseline):
    header, rows = table(env, "clientrecordnumber")
    changed = [[rows[0][0], rows[0][1]], ["Legacy EHR ID", "TEST-0001"], ["Legacy Patient ID", "PMX900999"]]
    export(env, 8, clientrecordnumber=(header + ["Last Name"], [r + ["EDITED"] for r in changed]))
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    # the header changed, so every existing row changed too: none is sent, only the new patient's row
    assert read(env, L2 + "clientrecordnumber.csv") == [header + ["Last Name"], ["Legacy Patient ID", "PMX900999", "EDITED"]]
    entry = recon(env)["files"]["clientrecordnumber.csv"]
    assert (entry["added"], entry["changed"], entry["sent"]) == (1, 2, 1)
    assert "clientrecordnumber: import as insert (no update)" in recon(env)["notes"] and load.balanced is True


def test_empty_delta_not_delivered(env, ctx, baseline):
    export(env, 8)                                                                   # nothing changed
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    assert (load.status, load.files, load.run_id) == ("empty", {}, DELTA)
    files = l2_files(env)
    assert "reconciliation.json" in files and all(f.startswith(("_hashes/", "_state/")) or f == "reconciliation.json"
                                                  for f in files)
    assert recon(env)["empty"] is True and recon(env)["balanced"] is True
    assert set(load.keys) >= {"demographicsmatch.csv", "clinical/EHR_S01_problems.csv"}   # the next baseline


# ---- further cases ----------------------------------------------------------------------------------------------------------

def test_an_appointment_moving_from_future_to_history_is_neither_cancelled_nor_duplicated(env, ctx, baseline):
    export(env, 8, appointment_future=(APPT, []), appointment_history=(APPT, FUTURE + HISTORY))
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    assert load.status == "empty" and recon(env)["appointments"]["unchanged"] == 3


def test_new_and_changed_pm_rows_are_sent_and_a_removed_patient_is_only_counted(env, ctx, baseline):
    header, rows = table(env, "demographicsmatch")
    current = [rows[0][:1] + ["01/16/1970"] + rows[0][2:]] + rows[1:3] + [["TESTPATIENT", "01/15/1970", "Legacy Patient ID",
                                                                          "PMX900999"]]    # PMX900202 obsolete: gone
    export(env, 8, demographicsmatch=(header, current))
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    assert read(env, L2 + "demographicsmatch.csv") == [header, current[0], current[3]]
    entry = recon(env)["files"]["demographicsmatch.csv"]
    assert (entry["added"], entry["changed"], entry["removed"], entry["unchanged"], entry["sent"]) == (1, 1, 1, 2, 2)
    assert load.files["demographicsmatch.csv"] == 2


def test_appointments_whose_key_fell_back_to_the_composite_are_refused_and_carried(env, ctx, baseline):
    blank = [r[:-1] + [""] for r in HISTORY]                                          # no PM appointment id any more
    export(env, 8, appointment_history=(APPT, blank))
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    assert not any(n.startswith("appointment") for n in load.files)
    assert recon(env)["appointments"]["note"] == "key changed since baseline"
    assert load.balanced is False and load.status == "awaiting_approval" and load.appointments_pending is None
    for name in ("appointment_future", "appointment_history"):                         # the baseline is carried unchanged
        assert env.objects.data[L2 + f"_hashes/{name}.csv.gz"] == env.objects.data[L1 + f"_hashes/{name}.csv.gz"]
        assert env.objects.data[L2 + f"_state/{name}.csv"] == env.objects.data[L1 + f"{name}.csv"]
    assert load.keys["appointment_history.csv"] == ("Appointment Record Number 1",)


def test_a_key_changed_since_the_baseline_is_never_compared(env, ctx, baseline):
    manifest = L1 + "_hashes/patientinsurance.csv.gz"
    lines = gzip.decompress(env.objects.data[manifest]).decode("ascii").splitlines()
    env.objects.put(manifest, gzip.compress(("\n".join(['#key=["Client Record Number 1"]'] + lines[1:]) + "\n").encode()))
    header, rows = table(env, "patientinsurance")
    export(env, 8, patientinsurance=(header, rows[:1]))
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    assert recon(env)["files"]["patientinsurance.csv"]["note"] == "key changed since baseline"
    assert "patientinsurance.csv" not in load.files and load.balanced is False
    assert env.objects.data[L2 + "_hashes/patientinsurance.csv.gz"] == env.objects.data[manifest]   # carried unchanged
    assert load.keys["patientinsurance.csv"] == ("Client Record Number 1",)


def test_a_clinical_entry_reported_in_two_overlapping_cycles_is_sent_once(env, ctx, baseline):
    edited = full.problem_rows(2, 100)
    edited[1] = edited[1][:4] + ["9999"] + edited[1][5:]                            # 5101's code changed
    new = ["Legacy Patient ID", "PMX900101", "TESTPATIENT", "01/15/1970", "4321", "11/23/2026", "5300"]
    export(env, 8)
    load = delta_loads.build_delta_load(ctx, delta_run(env, edited + [new]))          # 5100 again, unchanged
    assert read(env, L2 + "clinical/EHR_S01_problems.csv") == [full.PROBLEMS, edited[1], new]
    entry = recon(env)["clinical"]["EHR_S01_problems"]
    assert (entry["added"], entry["changed"], entry["unchanged"], entry["sent"]) == (1, 1, 1, 2)
    assert "clinical: additions and changes only" in recon(env)["notes"] and load.balanced is True


def test_the_clinical_full_state_manifest_merges_the_run_into_the_baseline(env, ctx, baseline, tmp_path):
    edited = [full.problem_rows(2, 100)[1][:4] + ["9999"] + full.problem_rows(2, 100)[1][5:]]
    export(env, 8)
    delta_loads.build_delta_load(ctx, delta_run(env, edited))
    (tmp_path / "m.gz").write_bytes(env.objects.data[L2 + "_hashes/EHR_S01_problems.csv.gz"])
    with row_hash.open_manifest(tmp_path / "m.gz") as (manifest_key, lines):
        merged = list(lines)
    key = manifest_key.columns
    key_of = {"5101": row_hash.key_hash(("src_problem_id",), ("5101",))}
    assert key == ("src_problem_id",) and len(merged) == 5                           # 5 baseline keys, 5101 replaced
    stable = edited[0][:5] + edited[0][6:]                                        # without the volatile Extraction Date
    assert (key_of["5101"], row_hash.row_hash(stable)) in merged and merged == sorted(merged)


def test_full_state_pm_manifests_equal_what_a_full_rebuild_produces(env, ctx, baseline, tmp_path):
    header, rows = table(env, "demographicsmatch")
    export(env, 8, demographicsmatch=(header, rows[1:]))
    delta_loads.build_delta_load(ctx, delta_run(env))
    (tmp_path / "d.csv").write_bytes(env.objects.data[f"{CLIENT}/extracts/run_8/demographicsmatch.csv"])
    row_hash.hash_csv(tmp_path / "d.csv", "demographicsmatch", row_hash.ATHENA_FILES["demographicsmatch"],
                      tmp_path / "m.gz", tmp_path)
    assert env.objects.data[L2 + "_hashes/demographicsmatch.csv.gz"] == (tmp_path / "m.gz").read_bytes()


def test_the_delta_build_is_idempotent_across_a_crash(env, ctx, baseline):
    export(env, 8, appointment_history=(APPT, HISTORY[:1]))
    run = delta_run(env)
    real, calls = env.objects.upload, {"n": 0}

    def dying(path, key):
        calls["n"] += 1
        if calls["n"] == 4:
            raise RuntimeError("killed")
        real(path, key)

    env.objects.upload = dying
    with pytest.raises(RuntimeError):
        delta_loads.build_delta_load(ctx, run)
    env.objects.upload = real
    first = delta_loads.build_delta_load(ctx, run)
    snapshot = {k: v for k, v in env.objects.data.items() if k.startswith(L2)}
    again = delta_loads.build_delta_load(ctx, run)
    assert {k: v for k, v in env.objects.data.items() if k.startswith(L2)} == snapshot and again.files == first.files


def test_a_delta_needs_its_baseline(env, ctx):
    with pytest.raises(loads.LoadError) as err:
        delta_loads.build_delta_load(ctx, delta_run(env))
    assert err.value.code == "NO_BASELINE"


def test_the_reconciliation_carries_counts_and_codes_only(env, ctx, baseline):
    export(env, 8, appointment_history=(APPT, HISTORY[:1]))
    delta_loads.build_delta_load(ctx, delta_run(env))
    text = json.dumps(recon(env))
    assert recon(env)["baseline"] == "L001" and recon(env)["touched"] == {"patients": 1}
    assert "TESTPATIENT" not in text and "PMX" not in text and "01/15/1970" not in text


# ---- the building stage and the outcomes ---------------------------------------------------------------------------------

def stored_delta(env, problems=None) -> Run:
    run = dataclasses.replace(delta_run(env, problems), pending_marks={"pm": DELTA, "ehr": "2026-11-24T11:00:00"})
    env.state.runs[DELTA] = run
    env.state.active = DELTA
    return run


def test_an_empty_delta_ends_the_run_empty_and_moves_every_mark_at_once(env, ctx, baseline):
    export(env, 8)
    stored_delta(env)
    env.controller(stages.registry(ctx)).tick()
    assert env.state.runs[DELTA].status == "empty" and env.state.loads["L002"].status == "empty"
    assert env.state.marks == {"pm": DELTA, "ehr": "2026-11-24T11:00:00", "last_load": "L002"}   # the next baseline


def test_a_delta_with_rows_waits_for_approval_and_keeps_the_marks(env, ctx, baseline):
    export(env, 8, appointment_history=(APPT, HISTORY[:1]))
    stored_delta(env)
    env.controller(stages.registry(ctx)).tick()
    assert env.state.runs[DELTA].status == "awaiting_approval" and env.state.marks == {"last_load": "L001"}
    env.operator().approve_load("L002", "Ops Reviewer")
    assert env.state.runs[DELTA].status == "delivered"
    assert env.state.marks == {"pm": DELTA, "ehr": "2026-11-24T11:00:00", "last_load": "L002"}   # no migration_done


def test_a_rejected_delta_leaves_the_marks_for_the_next_cycle(env, ctx, baseline):
    export(env, 8, appointment_history=(APPT, HISTORY[:1]))
    stored_delta(env)
    env.controller(stages.registry(ctx)).tick()
    env.operator().reject_load("L002", "Ops Reviewer", "NOT_WANTED")
    assert env.state.runs[DELTA].failed_in == "approval" and env.state.marks == {"last_load": "L001"}


def test_a_clinical_file_whose_key_changed_carries_its_baseline_manifest(env, ctx, baseline):
    manifest = L1 + "_hashes/EHR_S01_problems.csv.gz"
    lines = gzip.decompress(env.objects.data[manifest]).decode("ascii").splitlines()
    env.objects.put(manifest, gzip.compress(("\n".join(['#key=["src_other_id"]'] + lines[1:]) + "\n").encode()))
    export(env, 8)
    load = delta_loads.build_delta_load(ctx, delta_run(env, full.problem_rows(2, 100)))
    assert recon(env)["clinical"]["EHR_S01_problems"]["note"] == "key changed since baseline"
    assert env.objects.data[L2 + "_hashes/EHR_S01_problems.csv.gz"] == env.objects.data[manifest]   # full state kept
    assert "clinical/EHR_S01_problems.csv" not in load.files and load.balanced is False


def test_a_crlf_ehr_artifact_with_quoted_fields_is_sent_once(env, ctx, baseline):
    tricky = ["Legacy Patient ID", "PMX900101", "TEST, PATIENT", "01/15/1970", 'say "hi"\r\nnext', "11/23/2026", "5400"]
    export(env, 8)
    load = delta_loads.build_delta_load(ctx, delta_run(env, [tricky]))
    assert read(env, L2 + "clinical/EHR_S01_problems.csv") == [full.PROBLEMS, tricky]
    assert load.files["clinical/EHR_S01_problems.csv"] == 1


def test_a_touched_set_spanning_two_batches(env, ctx, baseline):
    edited = full.problem_rows(1, 200)[0][:4] + ["7777"] + full.problem_rows(1, 200)[0][5:]   # 5200 (baseline batch 2)
    parts = {"B0001": full.gz(full.PROBLEMS, full.problem_rows(2, 100)), "B0002": full.gz(full.PROBLEMS, [edited])}
    export(env, 8)
    load = delta_loads.build_delta_load(ctx, delta_run(env, parts=parts))
    assert read(env, L2 + "clinical/EHR_S01_problems.csv") == [full.PROBLEMS, edited]
    assert recon(env)["clinical"]["EHR_S01_problems"]["rows_in"] == 3 and load.balanced is True



def test_obsolete_patient_not_resent_as_new(env, ctx, baseline):
    header, demo = table(env, "demographicsmatch")
    export(env, 8, demographicsmatch=(header, [r for r in demo if r[3] != "PMX900102"]))   # obsolete: excluded now
    edited = full.problem_rows(2, 100)                                                  # 5101 belongs to PMX900102
    edited[1] = edited[1][:4] + ["9999"] + edited[1][5:]
    load = delta_loads.build_delta_load(ctx, delta_run(env, edited))
    assert "clinical/EHR_S01_problems.csv" not in load.files                           # nothing sent for them
    assert recon(env)["files"]["demographicsmatch.csv"]["removed"] == 1
    assert recon(env)["excluded"] == {"excluded_patients": 1, "excluded_clinical_rows": 1, "excluded_document_rows": 0}
    assert recon(env)["clinical"]["EHR_S01_problems"]["excluded_rows"] == 1



# ---- follow-up F1: volatile columns (the query's Extraction Date) -----------------------------------------------------------

def test_a_clinical_row_extracted_again_on_a_later_day_is_not_sent(env, ctx, baseline):
    export(env, 8)
    again = full.problem_rows(2, 100, extracted="11/24/2026")                           # same data, next day's stamp
    load = delta_loads.build_delta_load(ctx, delta_run(env, again))
    assert "clinical/EHR_S01_problems.csv" not in load.files and load.status == "empty"
    assert recon(env)["clinical"]["EHR_S01_problems"]["unchanged"] == 2


def test_a_real_change_is_still_sent_with_its_new_extraction_date(env, ctx, baseline):
    export(env, 8)
    again = full.problem_rows(2, 100, extracted="11/24/2026")
    again[1] = again[1][:4] + ["9999"] + again[1][5:]
    delta_loads.build_delta_load(ctx, delta_run(env, again))
    assert read(env, L2 + "clinical/EHR_S01_problems.csv") == [full.PROBLEMS, again[1]]


def test_manifests_with_different_volatile_lists_are_not_compared(env, ctx, baseline):
    manifest = L1 + "_hashes/EHR_S01_problems.csv.gz"
    lines = gzip.decompress(env.objects.data[manifest]).decode("ascii").splitlines()
    assert lines[1] == '#volatile=["Extraction Date"]'
    env.objects.put(manifest, gzip.compress(("\n".join(lines[:1] + lines[2:]) + "\n").encode()))   # an older manifest
    export(env, 8)
    load = delta_loads.build_delta_load(ctx, delta_run(env, full.problem_rows(2, 100, extracted="11/24/2026")))
    assert recon(env)["clinical"]["EHR_S01_problems"]["note"] == "key changed since baseline"
    assert env.objects.data[L2 + "_hashes/EHR_S01_problems.csv.gz"] == env.objects.data[manifest] and not load.balanced



# ---- M6 re-review follow-ups ---------------------------------------------------------------------------------------------

def test_unbalanced_staging_counts_never_make_an_empty_delta(env, ctx, baseline):
    export(env, 8)
    run = delta_run(env)
    batch = env.state.batch_map[(DELTA, "B0001")]
    env.state.batch_map[(DELTA, "B0001")] = dataclasses.replace(
        batch, load_counts={"PatientProfile": {"landed": 2, "loaded": 1, "nulled": 0}})
    load = delta_loads.build_delta_load(ctx, run)
    assert (load.status, load.balanced, load.files) == ("awaiting_approval", False, {})


def test_padded_patient_ids_match_on_both_sides(env, ctx, baseline):
    header, demo = table(env, "demographicsmatch")
    export(env, 8, demographicsmatch=(header, [r[:3] + [f" {r[3]} "] for r in demo]))   # padded in the export
    edited = full.problem_rows(2, 100)
    edited[1] = edited[1][:4] + ["9999"] + edited[1][5:]
    load = delta_loads.build_delta_load(ctx, delta_run(env, edited))
    assert load.files["clinical/EHR_S01_problems.csv"] == 1 and recon(env)["excluded"]["excluded_patients"] == 0


def test_excluded_document_rows_are_counted_in_a_delta(env, ctx, baseline):
    header, demo = table(env, "demographicsmatch")
    export(env, 8, demographicsmatch=(header, [r for r in demo if r[3] != "PMX900101"]))
    run = delta_run(env)
    env.objects.put(keys.part_key(CLIENT, DELTA, "B0001", "attachments", "attachments.csv.gz"),
                    full.gz(full.ATTACH, [["PMX900101", "TESTPATIENT", "01/15/1970", "D9", "D9.pdf", "k", "ab" * 32,
                                           "uploaded", ""]]))
    delta_loads.build_delta_load(ctx, run)
    assert recon(env)["documents"]["excluded_rows"] == 1 and recon(env)["excluded"]["excluded_document_rows"] == 1


def test_an_unbalanced_reconciliation_never_makes_an_empty_delta(env, ctx, baseline, monkeypatch):
    export(env, 8)                                                                   # nothing changed ...
    monkeypatch.setattr(delta_loads, "_balanced", lambda recon: False)               # ... but the counts do not add up
    load = delta_loads.build_delta_load(ctx, delta_run(env))
    assert (load.status, load.balanced) == ("awaiting_approval", False) and recon(env)["empty"] is False
