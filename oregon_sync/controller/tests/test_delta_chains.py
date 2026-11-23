"""Delta loads chained over several cycles (each load the next one's baseline), built over the in-memory fakes: the
composite-key appointment chain (deferred, never lost), and a chain with a rejected and an empty load. Synthetic data only.
   py -m pytest oregon_sync/controller/tests/test_delta_chains.py -q"""
from __future__ import annotations

import json
import logging

import pytest

from oregon_sync.controller import delta_loads, loads
from oregon_sync.controller.items import Load
from oregon_sync.controller.stages import StageContext
from oregon_sync.controller.tests import test_loads as full
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, FakeBox
from oregon_sync.controller.tests.test_delta_loads import APPT, FUTURE, HISTORY, delta_run, export, table

APPOINTMENTS = ("appointment_future", "appointment_history")


def prefix(load_id: str) -> str:
    return f"{CLIENT}/athena-loads/{load_id}/"


def recon(env, load_id: str) -> dict:
    return json.loads(env.objects.data[prefix(load_id) + "reconciliation.json"])


def rows(env, load_id: str, name: str) -> list[list[str]]:
    return full.read_csv(env.objects.data[prefix(load_id) + name])[1:]


def blank(appointments: list[list[str]]) -> list[list[str]]:
    """The appointments as today's ETL exports them: Appointment Record Number 1 empty."""
    return [r[:-1] + [""] for r in appointments]


@pytest.fixture
def ctx(env):
    return StageContext(env.state, env.objects, FakeBox(), env.clock, CLIENT, BUCKET, logging.getLogger("test.chain"))


def full_load(env, ctx, future, history) -> Load:
    full.put_batches(env)
    export(env, 7, appointment_future=(APPT, future), appointment_history=(APPT, history))
    load = loads.build_full_load(ctx, full.building())
    env.state.marks["last_load"] = "L001"
    return load


def cycle(env, ctx, n: int, outcome: str = "approved", problems=None, **files) -> Load:
    """Delta n (load L00n, ETL run 6 + n) over the export `files`; its outcome moves last_load like the operator would."""
    export(env, 6 + n, **files)
    run_id = f"R202612{n:02d}120000"                     # never the migration run's id (R20261123120000)
    load = delta_loads.build_delta_load(ctx, delta_run(env, problems, run_id, f"L00{n}", 6 + n))
    if outcome in ("approved", "empty"):
        env.state.marks["last_load"] = load.load_id
    return load


def test_composite_appointment_changes_are_deferred_by_every_delta_never_lost(env, ctx):
    l1 = full_load(env, ctx, blank(FUTURE), blank(HISTORY))
    assert l1.keys["appointment_history.csv"] != ("Appointment Record Number 1",)        # today's ETL: composite key
    header, demo = table(env, "demographicsmatch", 7)
    newcomer = ["TESTPATIENT", "01/15/1970", "Legacy Patient ID", "PMX900999"]
    moved = [HISTORY[0][:4] + ["01/22/2026", "14:00"] + HISTORY[0][6:]]                 # 5002 rescheduled, 5003 deleted
    changed = dict(appointment_future=(APPT, blank(FUTURE)), appointment_history=(APPT, blank(moved)),
                   demographicsmatch=(header, demo + [newcomer]))
    l2 = cycle(env, ctx, 2, **changed)                                                  # something else to send
    assert l2.status == "awaiting_approval" and l2.balanced is True and l2.appointments_pending == "composite"
    assert recon(env, "L002")["appointments"]["note"].startswith("appointments: not diffed - unsafe key (baseline carried")
    assert not any(name.startswith("appointment") for name in l2.files)                 # nothing sent ...
    for load_id in ("L002",):                                                            # ... and nothing absorbed
        for name in APPOINTMENTS:
            assert env.objects.data[prefix(load_id) + f"_hashes/{name}.csv.gz"] == env.objects.data[prefix("L001") +
                                                                                                    f"_hashes/{name}.csv.gz"]
            assert env.objects.data[prefix(load_id) + f"_state/{name}.csv"] == env.objects.data[prefix("L001") + f"{name}.csv"]
    l3 = cycle(env, ctx, 3, **changed)                                                  # the next cycle: still pending
    assert l3.status == "empty" and l3.appointments_pending == "composite" and l3.files == {}
    for name in APPOINTMENTS:
        assert env.objects.data[prefix("L003") + f"_hashes/{name}.csv.gz"] == env.objects.data[prefix("L001") +
                                                                                               f"_hashes/{name}.csv.gz"]
    with_ids = dict(changed, appointment_future=(APPT, FUTURE), appointment_history=(APPT, moved))
    l4 = cycle(env, ctx, 4, **with_ids)                                                 # the ETL fills the id now
    assert recon(env, "L004")["appointments"]["note"] == "key changed since baseline"
    assert l4.balanced is False and not any(name.startswith("appointment") for name in l4.files)
    for name in APPOINTMENTS:                                                            # still carried, byte for byte
        assert env.objects.data[prefix("L004") + f"_hashes/{name}.csv.gz"] == env.objects.data[prefix("L001") +
                                                                                               f"_hashes/{name}.csv.gz"]


def test_an_appointment_only_change_under_the_unsafe_key_ends_empty_and_pending(env, ctx):
    full_load(env, ctx, blank(FUTURE), blank(HISTORY))
    load = cycle(env, ctx, 2, appointment_future=(APPT, blank(FUTURE)), appointment_history=(APPT, blank(HISTORY[:1])))
    assert (load.status, load.files, load.appointments_pending, load.balanced) == ("empty", {}, "composite", True)


def test_a_chain_with_a_rejected_and_an_empty_load(env, ctx):
    full_load(env, ctx, FUTURE, HISTORY)
    header, demo = table(env, "demographicsmatch", 7)
    edited = [demo[0][:1] + ["01/16/1970"] + demo[0][2:]] + demo[1:]
    deleted = dict(appointment_history=(APPT, HISTORY[:1]), demographicsmatch=(header, edited))
    l2 = cycle(env, ctx, 2, outcome="rejected", **deleted)                              # 5003 cancelled, then rejected
    assert l2.files["appointment_cancel.csv"] == 1
    cycle(env, ctx, 3, **deleted)                                                       # re-detected against L001
    assert rows(env, "L003", "appointment_cancel.csv")[0][-1] == "5003" and recon(env, "L003")["baseline"] == "L001"
    l4 = cycle(env, ctx, 4, outcome="empty", **deleted)                                 # no double cancellation
    assert l4.status == "empty" and recon(env, "L004")["baseline"] == "L003"
    back = dict(appointment_history=(APPT, []), demographicsmatch=(header, demo))       # DOB back; 5002 deleted now
    l5 = cycle(env, ctx, 5, **back)
    assert recon(env, "L005")["baseline"] == "L004"
    assert rows(env, "L005", "demographicsmatch.csv") == [demo[0]]                       # changed back: sent again
    assert [r[-1] for r in rows(env, "L005", "appointment_cancel.csv")] == ["5002"]      # read back from L004's _state
    assert l5.balanced is True and "appointment_cancel.csv" in l5.files



def test_a_repeated_id_in_the_baseline_is_pending_until_the_appointments_are_re_migrated(env, ctx):
    twice = HISTORY + [HISTORY[1][:5] + ["11:00"] + HISTORY[1][6:]]               # 5003 twice: a source data error
    full_load(env, ctx, FUTURE, twice)
    load = cycle(env, ctx, 2, appointment_future=(APPT, FUTURE), appointment_history=(APPT, twice[:2]))   # fixed at source
    note = recon(env, "L002")["appointments"]["note"]
    assert load.appointments_pending == "baseline_duplicate_keys" and "repeated appointment id in the baseline" in note
    assert "re-migration" in note and "cannot clear" in note                       # carried into every later load


def test_a_repeated_id_only_in_the_export_is_pending_until_fixed_at_the_source(env, ctx):
    full_load(env, ctx, FUTURE, HISTORY)
    twice = HISTORY + [HISTORY[1][:5] + ["11:00"] + HISTORY[1][6:]]
    load = cycle(env, ctx, 2, appointment_future=(APPT, FUTURE), appointment_history=(APPT, twice))
    note = recon(env, "L002")["appointments"]["note"]
    assert load.appointments_pending == "duplicate_keys" and "fixed at the source" in note
    assert "baseline" not in note.split("(")[0]
