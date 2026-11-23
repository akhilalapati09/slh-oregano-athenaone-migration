"""Operator commands of the controller that need only the state store and the object store (no queue, no loop):
status (counts and ids only), approve-load, resume and fail-run. main.py wires them to the CLI.

    ops = Operator(state, objects, "acme", time.time)
    for line in ops.status(None): print(line)          # the active run; ControllerError(NO_RUN) for an unknown --run
    ops.approve_load("L001", "Ops Reviewer")           # copies to approved/, then marks the load approved
    ops.resume(None)                                   # an agent_unavailable run back to planning / extracting
    ops.fail_run(None, "POISON_EHR_BATCH")             # give up on a run (e.g. a command the agent never finishes)
A refused request raises ControllerError(code); every state write is conditional. Output carries ids, counts and codes only."""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from oregon_sync.controller import planner
from oregon_sync.controller.items import STEP_STATUSES, STEPS, Run, bump, resumed, utc_iso

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

log = logging.getLogger(__name__)

_LOAD_ID = re.compile(r"L[0-9]{3,}")
_APPROVER = re.compile(r"[A-Za-z0-9 ._@-]{1,64}")
_REASON = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")  # an identifier-shaped code, never free text
FINISHED = ("failed", "delivered", "empty")


class ControllerError(RuntimeError):
    """A refused operator request; carries a stable code only."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Operator:
    def __init__(self, state: StateStorePort, objects: ObjectStore, client: str, now: Callable[[], float]):
        self._state, self._objects, self._client, self._now = state, objects, client, now

    def _run(self, run_id: str | None) -> Run | None:
        """The named run (ControllerError NO_RUN when it does not exist) or the active one (None when there is none)."""
        if run_id is not None:
            run = self._state.get_run(run_id)
            if run is None:
                raise ControllerError("NO_RUN")
            return run
        active = self._state.get_active_run_id()
        return self._state.get_run(active) if active is not None else None

    def status(self, run_id: str | None) -> list[str]:
        """Counts and ids only (no patient ids): run, batches by step status, what is outstanding (bootstrap kinds, batch id/step
        pairs) so a stuck command is visible, bootstrap progress and marks."""
        run = self._run(run_id)
        marks = " ".join(f"mark_{name}={self._state.get_mark(name)}" for name in ("pm", "ehr", "migration_done"))
        if run is None:
            return ["run=none", marks]
        batches = self._state.batches(run.run_id)
        lines = [f"run={run.run_id} phase={run.phase} status={run.status} started_at={run.started_at}", f"batches={len(batches)}"]
        for step in STEPS:
            counts = Counter(b.steps[step] for b in batches if step in b.steps)
            if counts:
                lines.append(f"step={step} " + " ".join(f"{s}={counts[s]}" for s in STEP_STATUSES if counts[s]))
        outstanding = len(run.bootstrap) + planner.outstanding(batches)
        steps = [f"{b.batch_id}/{s}" for b in batches for s in STEPS if b.steps.get(s) == "sent"]
        lines += [
            f"outstanding_commands={outstanding} bootstrap_outstanding={len(run.bootstrap)}",
            f"outstanding_bootstrap={','.join(sorted(run.bootstrap.values())) or 'none'}",
            f"outstanding_steps={','.join(steps) or 'none'}",
            f"bootstrap_done={','.join(sorted(run.bootstrap_done))}",
            f"{marks} pending_marks={','.join(sorted(run.pending_marks))}",
            f"last_result_at={utc_iso(run.last_result_at)}",
        ]
        return lines

    def approve_load(self, load_id: str, by: str) -> int:
        """Server-side copies of <client>/athena-loads/<load>/ (minus approved/) into its approved/ folder, then the load is
        marked approved (conditional put). Copies are idempotent, so a retry after a partial failure is safe. Returns the file
        count."""
        if not _LOAD_ID.fullmatch(load_id):
            raise ControllerError("BAD_LOAD_ID")
        if not _APPROVER.fullmatch(by):
            raise ControllerError("BAD_APPROVER")
        load = self._state.get_load(load_id)
        if load is None:
            raise ControllerError("NO_LOAD")
        if load.status != "awaiting_approval":
            raise ControllerError("NOT_AWAITING_APPROVAL")
        prefix = f"{self._client}/athena-loads/{load_id}/"
        files = [k for k in self._objects.keys(prefix) if not k.startswith(prefix + "approved/")]
        if not files:
            raise ControllerError("EMPTY_LOAD")
        for key in files:
            self._objects.copy(key, prefix + "approved/" + key.removeprefix(prefix))
        approved = bump(replace(load, status="approved", approved_by=by, approved_at=utc_iso(self._now())))
        self._state.put_load(approved, load.version)
        log.info("load_approved load=%s files=%d", load_id, len(files))  # the approver's name is not logged
        return len(files)

    def _required_run(self, run_id: str | None) -> Run:
        run = self._run(run_id)
        if run is None:
            raise ControllerError("NO_RUN")
        return run

    def resume(self, run_id: str | None) -> Run:
        """An agent_unavailable run back to planning / extracting with a fresh silence clock (conditional put); the running
        service picks it up on its next tick and re-sends the outstanding commands with their same ids."""
        run = self._required_run(run_id)
        if run.status != "agent_unavailable":
            raise ControllerError("NOT_AGENT_UNAVAILABLE")
        stored = bump(resumed(run, self._now()))
        self._state.put_run(stored, run.version)
        log.info("run_resumed run=%s status=%s reason=operator", run.run_id, stored.status)
        return stored

    def fail_run(self, run_id: str | None, reason: str) -> Run:
        """Marks a run failed (conditional put), e.g. for a command the agent can never finish; the reason code is logged with
        the run id. Marks are not touched. A finished run (failed / delivered / empty) is refused."""
        if not _REASON.fullmatch(reason):
            raise ControllerError("BAD_REASON")
        run = self._required_run(run_id)
        if run.status in FINISHED:
            raise ControllerError("RUN_FINISHED")
        stored = bump(replace(run, status="failed"))
        self._state.put_run(stored, run.version)
        log.warning("run_failed_by_operator run=%s reason=%s previous=%s", run.run_id, reason, run.status)
        return stored
