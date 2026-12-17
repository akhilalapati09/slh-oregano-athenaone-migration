"""A long encounter run as a saved job: the agent plans it once, then does one batch at a time between commands.

    job = EncounterJob(state_dir / "encounter_job", run_batch, transient=is_transient, publish=upload_status)
    job.start("enc1", {"1001": None, "1002": ["48213977"]})     # patient -> its documents; None = every visit note
    while job.active(): job.step()                              # the agent loop calls step() whenever the queue is empty

Why a job and not a command: a queue message lives 12 hours at most and blocks ping and update_agent while it runs.
Restart, update or crash: plan.json and progress.jsonl are on disk (one fsynced line per finished batch), so the job goes on with
the first unfinished batch. A batch is safe to repeat: the same input gives the same S3 keys.
Temporary faults (network, database away) wait and try again for as long as it takes; any other fault sets the batch aside
after MAX_TRIES; MAX_FAILED_IN_A_ROW set aside in a row pause the job. resume() tries the batches set aside again.
The plan holds patient ids: local state folder only. status() and everything published hold counts and codes only."""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

BATCH_SIZE = 25                                       # patients: a few minutes, so a ping never waits long
MAX_TRIES = 3
MAX_FAILED_IN_A_ROW = 5
FIRST_WAIT_S, MAX_WAIT_S = 15, 300
OPEN = ("running", "paused")
MAX_FAILED_SHOWN = 50

Patients = Mapping[str, list[str] | None]
RunBatch = Callable[[str, dict[str, Any]], dict[str, int]]


class JobError(RuntimeError):
    """str() is the code: JOB_OPEN, NO_JOB, NO_PATIENTS."""


class EncounterJob:
    def __init__(self, folder: Path, run_batch: RunBatch, transient: Callable[[BaseException], bool],
                 publish: Callable[[dict[str, Any]], None] = lambda _status: None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._folder, self._run_batch, self._transient = folder, run_batch, transient
        self._publish, self._clock = publish, clock
        self._plan: dict[str, Any] | None = None
        self._state: dict[str, str] = {}
        self._results: dict[str, dict[str, Any]] = {}  # batch id -> its last line
        self._tries, self._waits, self._not_before = 0, 0, 0.0
        self._load()

    # ---------- commands ----------

    def start(self, run_id: str, patients: Patients, batch_size: int = BATCH_SIZE) -> dict[str, Any]:
        if self._state.get("state") in OPEN:
            raise JobError("JOB_OPEN")
        if not patients:
            raise JobError("NO_PATIENTS")
        names = list(patients)
        batches = [{"batch_id": f"b{n:05d}", "patients": {p: patients[p] for p in names[i:i + batch_size]}}
                   for n, i in enumerate(range(0, len(names), batch_size), 1)]
        shutil.rmtree(self._folder, ignore_errors=True)
        self._folder.mkdir(parents=True)
        self._write("plan.json", {"run_id": run_id, "patients": len(names), "batches": batches})
        self._set_state("running")                    # written last: a crash before it leaves no half-planned job
        self._load()
        log.info("encounter_job_started run_id=%s patients=%d batches=%d", run_id, len(names), len(batches))
        return self.status()

    def pause(self, reason: str = "OPERATOR") -> dict[str, Any]:
        self._require()
        self._set_state("paused", reason)
        return self.status()

    def resume(self) -> dict[str, Any]:
        self._require()
        if self._state["state"] == "cancelled":
            raise JobError("NO_JOB")
        self._results = {k: v for k, v in self._results.items() if v["status"] == "done"}
        self._rewrite_progress()
        self._tries, self._waits, self._not_before = 0, 0, 0.0
        self._set_state("running" if self._next() else "done")
        return self.status()

    def cancel(self) -> dict[str, Any]:
        self._require()
        self._set_state("cancelled")
        return self.status()

    def status(self) -> dict[str, Any]:
        if self._plan is None:
            return {"state": "none"}
        done = [r for r in self._results.values() if r["status"] == "done"]
        failed = [{"batch_id": k, "code": r["code"]} for k, r in self._results.items() if r["status"] == "failed"]
        counts: Counter[str] = Counter()
        for r in done:
            counts.update(r["counts"])
        return {"run_id": self._plan["run_id"], **self._state, "patients": self._plan["patients"],
                "batches": len(self._plan["batches"]), "batches_done": len(done), "batches_failed": len(failed),
                "failed": failed[:MAX_FAILED_SHOWN], "counts": dict(counts)}

    # ---------- the work ----------

    def active(self) -> bool:
        return self._state.get("state") == "running"

    def step(self) -> bool:
        """Runs (or tries) one batch; False when there is nothing to do now. Never raises for a batch's fault."""
        batch = self._next() if self.active() else None
        if batch is None or self._clock() < self._not_before:
            return False
        started = self._clock()
        try:
            counts = self._run_batch(self._plan["run_id"], batch)
        except Exception as exc:  # noqa: BLE001 - one bad batch must not stop the job or the agent
            self._fault(batch["batch_id"], exc)
            return True
        self._finish({"batch_id": batch["batch_id"], "status": "done", "counts": counts,
                      "seconds": round(self._clock() - started)})
        return True

    def _fault(self, batch_id: str, exc: Exception) -> None:
        code = getattr(exc, "code", "")
        code = code if isinstance(code, str) and code.isidentifier() else type(exc).__name__       # never its text
        temporary = self._transient(exc)
        self._tries += not temporary
        self._waits += 1
        log.warning("encounter_batch_fault batch=%s code=%s temporary=%d", batch_id, code, temporary)
        if self._tries >= MAX_TRIES:
            self._finish({"batch_id": batch_id, "status": "failed", "code": code})
        else:
            self._not_before = self._clock() + min(MAX_WAIT_S, FIRST_WAIT_S * 2 ** min(self._waits - 1, 10))

    def _finish(self, result: dict[str, Any]) -> None:
        with (self._folder / "progress.jsonl").open("ab") as fh:
            fh.write(json.dumps(result).encode() + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._results[result["batch_id"]] = result
        self._tries, self._waits, self._not_before = 0, 0, 0.0
        last = list(self._results.values())[-MAX_FAILED_IN_A_ROW:]
        if self._next() is None:
            failed = any(r["status"] == "failed" for r in self._results.values())
            self._set_state("done_with_failures" if failed else "done")
        elif len(last) == MAX_FAILED_IN_A_ROW and all(r["status"] == "failed" for r in last):
            self._set_state("paused", "TOO_MANY_FAILURES")
        log.info("encounter_batch batch=%s status=%s done=%d of=%d", result["batch_id"], result["status"], len(self._results),
                 len(self._plan["batches"]))
        try:
            self._publish(self.status())
        except Exception as exc:  # noqa: BLE001 - the status copy is a convenience; the job itself is on disk
            log.warning("encounter_status_not_published code=%s", type(exc).__name__)

    def _next(self) -> dict[str, Any] | None:
        return next((b for b in self._plan["batches"] if b["batch_id"] not in self._results), None) if self._plan else None

    # ---------- the folder ----------

    def _require(self) -> None:
        if self._plan is None:
            raise JobError("NO_JOB")

    def _set_state(self, state: str, reason: str = "") -> None:
        self._state = {"state": state, **({"reason": reason} if reason else {})}
        self._write("state.json", self._state)

    def _write(self, name: str, content: Any) -> None:
        part = self._folder / f"{name}.part"
        with part.open("wb") as fh:
            fh.write(json.dumps(content).encode())
            fh.flush()
            os.fsync(fh.fileno())
        part.replace(self._folder / name)

    def _rewrite_progress(self) -> None:
        part = self._folder / "progress.part"
        part.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in self._results.values()))
        part.replace(self._folder / "progress.jsonl")

    def _load(self) -> None:
        state = self._folder / "state.json"
        if not state.is_file():
            return
        self._plan = json.loads((self._folder / "plan.json").read_bytes())
        self._state, self._results = json.loads(state.read_bytes()), {}
        progress = self._folder / "progress.jsonl"
        data = progress.read_bytes() if progress.is_file() else b""
        whole = data[:data.rfind(b"\n") + 1]          # a torn last line: that batch is run again
        for line in whole.splitlines():
            result = json.loads(line)
            self._results[result["batch_id"]] = result
        if len(whole) != len(data):
            self._rewrite_progress()
