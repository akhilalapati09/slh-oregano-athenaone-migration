"""Operator commands of the controller that need only the state store and the object store (no queue, no loop):
status (counts only) and approve-load. main.py wires them to the CLI.

    ops = Operator(state, objects, "acme", time.time)
    for line in ops.status(None): print(line)          # the active run; ControllerError(NO_RUN) for an unknown --run
    ops.approve_load("L001", "Ops Reviewer")           # copies to approved/, then marks the load approved
A refused request raises ControllerError(code); every state write is conditional. Output carries ids, counts and codes only."""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from oregon_sync.controller import planner
from oregon_sync.controller.items import STEP_STATUSES, STEPS, Run, bump, utc_iso

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

log = logging.getLogger(__name__)

_LOAD_ID = re.compile(r"L[0-9]{3,}")
_APPROVER = re.compile(r"[A-Za-z0-9 ._@-]{1,64}")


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
        """Counts only (no patient ids): run, batches by step status, outstanding commands, bootstrap progress and marks."""
        run = self._run(run_id)
        marks = f"mark_pm={self._state.get_mark('pm')} mark_ehr={self._state.get_mark('ehr')}"
        if run is None:
            return ["run=none", marks]
        batches = self._state.batches(run.run_id)
        lines = [f"run={run.run_id} phase={run.phase} status={run.status} started_at={run.started_at}", f"batches={len(batches)}"]
        for step in STEPS:
            counts = Counter(b.steps[step] for b in batches if step in b.steps)
            if counts:
                lines.append(f"step={step} " + " ".join(f"{s}={counts[s]}" for s in STEP_STATUSES if counts[s]))
        outstanding = len(run.bootstrap) + planner.outstanding(batches)
        lines += [
            f"outstanding_commands={outstanding} bootstrap_outstanding={len(run.bootstrap)}",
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
