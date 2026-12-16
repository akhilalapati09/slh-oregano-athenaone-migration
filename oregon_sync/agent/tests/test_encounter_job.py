"""The saved encounter job: batches one at a time between commands, resume after a restart, faults. No database, no S3."""
from __future__ import annotations

import json

import pytest

from oregon_sync.agent.encounter_job import MAX_FAILED_IN_A_ROW, MAX_TRIES, EncounterJob, JobError

PATIENTS = {f"P{n}": None for n in range(5)}


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


class Runner:
    """run_batch fake: records batches; faults maps batch id -> list of exceptions raised before it succeeds."""

    def __init__(self, faults=None):
        self.done, self.faults = [], dict(faults or {})

    def __call__(self, run_id, batch):
        if self.faults.get(batch["batch_id"]):
            raise self.faults[batch["batch_id"]].pop(0)
        self.done.append((batch["batch_id"], list(batch["patients"])))
        return {"notes": len(batch["patients"])}


class Temporary(Exception):
    pass


def job(tmp_path, runner, clock=None, published=None):
    return EncounterJob(tmp_path / "job", runner, transient=lambda e: isinstance(e, Temporary), clock=clock or Clock(),
                        publish=(published if published is not None else []).append)


def test_job_runs_one_batch_per_step_until_done(tmp_path):
    r = Runner()
    j = job(tmp_path, r)
    assert not j.active() and not j.step()
    j.start("run1", PATIENTS, batch_size=2)
    assert j.active()
    while j.step():
        pass
    assert r.done == [("b00001", ["P0", "P1"]), ("b00002", ["P2", "P3"]), ("b00003", ["P4"])]
    s = j.status()
    assert (s["state"], s["batches"], s["batches_done"], s["counts"]) == ("done", 3, 3, {"notes": 5}) and not j.active()


def test_restart_goes_on_with_the_next_batch(tmp_path):
    first = Runner()
    j = job(tmp_path, first)
    j.start("run1", PATIENTS, batch_size=2)
    j.step()
    second = Runner()
    again = job(tmp_path, second)
    assert again.active()
    while again.step():
        pass
    assert [b for b, _ in second.done] == ["b00002", "b00003"] and again.status()["counts"] == {"notes": 5}


def test_torn_last_progress_line_is_run_again(tmp_path):
    j = job(tmp_path, Runner())
    j.start("run1", PATIENTS, batch_size=2)
    j.step()
    with (tmp_path / "job" / "progress.jsonl").open("ab") as fh:
        fh.write(b'{"batch_id": "b000')
    r = Runner()
    again = job(tmp_path, r)
    while again.step():
        pass
    assert [b for b, _ in r.done] == ["b00002", "b00003"]
    assert job(tmp_path, Runner()).status()["batches_done"] == 3                       # the file is readable afterwards


def test_temporary_fault_waits_and_never_gives_the_batch_up(tmp_path):
    clock, r = Clock(), Runner({"b00001": [Temporary()] * 8})
    j = job(tmp_path, r, clock)
    j.start("run1", PATIENTS, batch_size=5)
    assert j.step() and not r.done
    assert not j.step()                                                                # still waiting: nothing is tried
    while not r.done:
        clock.t += 400
        j.step()
    assert j.status()["state"] == "done" and j.status()["batches_failed"] == 0


def test_bad_batch_is_set_aside_and_the_others_go_on(tmp_path):
    clock, r = Clock(), Runner({"b00001": [ValueError("P0 Smith")] * 99})
    j = job(tmp_path, r, clock)
    j.start("run1", PATIENTS, batch_size=2)
    for _ in range(MAX_TRIES + 2):
        clock.t += 400
        j.step()
    s = j.status()
    assert [b for b, _ in r.done] == ["b00002", "b00003"]
    assert (s["state"], s["batches_failed"], s["failed"]) == ("done_with_failures", 1, [{"batch_id": "b00001", "code": "ValueError"}])
    assert "Smith" not in (tmp_path / "job" / "progress.jsonl").read_text()


def test_resume_tries_the_failed_batches_again(tmp_path):
    clock, r = Clock(), Runner({"b00001": [ValueError()] * MAX_TRIES})
    j = job(tmp_path, r, clock)
    j.start("run1", PATIENTS, batch_size=5)
    for _ in range(MAX_TRIES):
        clock.t += 400
        j.step()
    assert j.status()["state"] == "done_with_failures"
    j.resume()
    j.step()
    assert j.status()["state"] == "done" and len(r.done) == 1


def test_many_failed_batches_in_a_row_pause_the_job(tmp_path):
    patients = {f"P{n}": None for n in range(MAX_FAILED_IN_A_ROW + 3)}
    clock, r = Clock(), Runner({f"b{n:05d}": [ValueError()] * 99 for n in range(1, 50)})
    j = job(tmp_path, r, clock)
    j.start("run1", patients, batch_size=1)
    for _ in range(MAX_TRIES * (MAX_FAILED_IN_A_ROW + 3)):
        clock.t += 400
        j.step()
    s = j.status()
    assert (s["state"], s["reason"], s["batches_failed"]) == ("paused", "TOO_MANY_FAILURES", MAX_FAILED_IN_A_ROW)


def test_pause_survives_a_restart_and_resume_goes_on(tmp_path):
    j = job(tmp_path, Runner())
    j.start("run1", PATIENTS, batch_size=2)
    j.pause()
    again = job(tmp_path, Runner())
    assert again.status()["state"] == "paused" and not again.active() and not again.step()
    again.resume()
    assert again.step()


def test_second_start_is_refused_while_a_job_is_open_and_allowed_after_cancel(tmp_path):
    j = job(tmp_path, Runner())
    j.start("run1", PATIENTS)
    for run in ("run2", "run1"):
        with pytest.raises(JobError, match="JOB_OPEN"):
            j.start(run, PATIENTS)
    j.cancel()
    assert j.status()["state"] == "cancelled"
    j.start("run2", PATIENTS)
    assert j.status()["run_id"] == "run2"


def test_empty_start_and_commands_without_a_job_are_refused(tmp_path):
    j = job(tmp_path, Runner())
    with pytest.raises(JobError, match="NO_PATIENTS"):
        j.start("run1", {})
    for action in (j.pause, j.resume, j.cancel):
        with pytest.raises(JobError, match="NO_JOB"):
            action()
    assert j.status() == {"state": "none"}


def test_chosen_documents_stay_with_their_patient(tmp_path):
    seen = []
    j = job(tmp_path, lambda run, batch: seen.append(batch["patients"]) or {})
    j.start("run1", {"P1": ["11", "12"], "P2": ["21"]}, batch_size=1)
    while j.step():
        pass
    assert seen == [{"P1": ["11", "12"]}, {"P2": ["21"]}]


def test_progress_is_published_without_patient_ids(tmp_path):
    published = []
    j = job(tmp_path, Runner(), published=published)
    j.start("run1", PATIENTS, batch_size=3)
    while j.step():
        pass
    assert [p["batches_done"] for p in published] == [1, 2] and not [p for p in published if '"P' in json.dumps(p)]
