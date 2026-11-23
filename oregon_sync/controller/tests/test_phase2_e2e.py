"""Phase 1 then Phase 2 end to end over the in-memory fakes: the migration run approved as L001, source changes in the fake
agent, a scheduled delta whose load L002 holds exactly the changed rows, then a delta with no change that ends empty.
Synthetic data only.   py -m pytest oregon_sync/controller/tests/test_phase2_e2e.py -q"""
from __future__ import annotations

import json
import logging

from oregon_sync.controller import service as svc
from oregon_sync.controller import stages
from oregon_sync.controller.tests import test_loads as full
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, FakeBox, row_digest, run_of
from oregon_sync.controller.tests.test_delta_loads import APPT

H = 3600
PATIENTS = ((900001, "PMX900001", 1), (900002, "PMX900002", 1))
NEW = (900003, "PMX900003", 1)
FUTURE = ["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "12/01/2026", "09:00", "", "PMX900001", "5001"]
HISTORY = ["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "01/15/2026", "09:00", "", "PMX900001", "5002"]
RESCHEDULED = FUTURE[:4] + ["12/08/2026", "14:00"] + FUTURE[6:]


def export(env, etl_run: int, pids: list[str], future: list[list[str]], history: list[list[str]]) -> None:
    """What etl/run_etl.py would export from the staging database: one demographics and one CRN row per patient."""
    full.put_export(env, pids=pids, etl_run=etl_run)
    prefix = f"{CLIENT}/extracts/run_{etl_run}/"
    crn = [["Legacy Patient ID", pid] for pid in pids] + [["Legacy EHR ID", "TEST-0001"]]
    for name, header, rows in (("clientrecordnumber", ["Record Number Category", "Client Record Number"], crn),
                               ("appointment_future", APPT, future), ("appointment_history", APPT, history)):
        env.objects.put(f"{prefix}{name}.csv", full.csv_bytes(header, rows))


def snapshot(patients, appointments) -> dict:
    return {"PatientProfile": [(p, p, row_digest(pm)) for p, pm, _ in patients],
            "Appointments": [(pk, owner, row_digest(text)) for pk, owner, text in appointments]}


def drive(env, ctl, until: str, ticks: int = 12) -> None:
    for _ in range(ticks):
        env.agent.answer()
        ctl.tick()
        if run_of(env).status == until:
            return
    raise AssertionError(f"run is {run_of(env).status}, expected {until}")


def test_migration_then_a_delta_with_exactly_the_changes_then_an_empty_delta(env):
    ctx = stages.StageContext(env.state, env.objects, FakeBox(), env.clock, CLIENT, BUCKET, logging.getLogger("test.e2e"))
    ctl = svc.Controller(env.state, env.queue, env.objects, CLIENT, BUCKET, env.clock, env.ids, stages.registry(ctx),
                         schedule_hours=24)
    agent = env.agent
    agent.patients = PATIENTS
    agent.snapshot = snapshot(PATIENTS, [(5001, 900001, "12/01 09:00"), (5002, 900001, "01/15 09:00")])
    agent.problems = {"PMX900001": [("7001", "A")], "PMX900002": [("7002", "B")]}

    # ---- Phase 1: migration L001, approved
    migration = ctl.start_run(None)
    drive(env, ctl, "building")
    export(env, 7, ["PMX900001", "PMX900002"], [FUTURE], [HISTORY])
    env.operator().etl_done(7, None)
    drive(env, ctl, "awaiting_approval")
    env.operator().approve_load("L001", "Ops Reviewer")
    assert env.state.marks["last_load"] == "L001" and env.state.marks["migration_done"] == migration.run_id

    # ---- the source changes: a new patient, a rescheduled and a deleted appointment, an edited problem
    agent.patients = PATIENTS + (NEW,)
    agent.snapshot = snapshot(PATIENTS + (NEW,), [(5001, 900001, "12/08 14:00")])
    agent.problems = {"PMX900001": [("7001", "A")], "PMX900002": [("7002", "C")]}
    agent.changed_ehr = ["PMX900002"]

    # ---- Phase 2: the scheduled delta
    env.clock.t += 24 * H
    drive(env, ctl, "building")
    delta = run_of(env)
    assert delta.phase == "delta" and delta.touched["patients"] == 3 and delta.touched["new"] == 1
    export(env, 8, ["PMX900001", "PMX900002", "PMX900003"], [RESCHEDULED], [])
    env.operator().etl_done(8, None)
    drive(env, ctl, "awaiting_approval")
    load = env.state.loads["L002"]
    assert load.files == {"demographicsmatch.csv": 1, "clientrecordnumber.csv": 1, "appointment_future.csv": 1,
                          "appointment_cancel.csv": 1, "clinical/EHR_S01_problems.csv": 1}
    prefix = f"{CLIENT}/athena-loads/L002/"
    assert full.read_csv(env.objects.data[prefix + "demographicsmatch.csv"])[1][3] == "PMX900003"
    assert full.read_csv(env.objects.data[prefix + "clientrecordnumber.csv"])[1:] == [["Legacy Patient ID", "PMX900003"]]
    assert full.read_csv(env.objects.data[prefix + "appointment_future.csv"])[1:] == [RESCHEDULED]
    cancel = full.read_csv(env.objects.data[prefix + "appointment_cancel.csv"])[1:]
    assert cancel == [HISTORY[:6] + ["deleted in source"] + HISTORY[7:]]
    problems = full.read_csv(env.objects.data[prefix + "clinical/EHR_S01_problems.csv"])[1:]
    assert [(r[4], r[5], r[6]) for r in problems] == [("C", "11/24/2026", "7002")]   # 7001: new stamp only, not sent
    recon = json.loads(env.objects.data[prefix + "reconciliation.json"])
    assert recon["balanced"] is True and load.balanced is True
    env.operator().approve_load("L002", "Ops Reviewer")
    assert run_of(env).status == "delivered" and env.state.marks["last_load"] == "L002"
    assert env.state.marks["pm"] == delta.run_id

    # ---- the next cycle: nothing changed
    agent.changed_ehr = []
    env.clock.t += 24 * H
    drive(env, ctl, "empty")
    quiet = run_of(env)
    assert quiet.run_id != delta.run_id and quiet.touched["patients"] == 0 and env.state.batches(quiet.run_id) == []
    assert env.state.marks["pm"] == quiet.run_id and env.state.marks["last_load"] == "L002"
