"""The marks a finished run moves: its pending pm / ehr marks, last_load (the id of the load the next delta diffs against)
and, for a migration run, migration_done - written by approve-load, and by the `empty` outcome of a delta run.

    commit_run_marks(state, run, "L002")    # pending marks, then last_load, then migration_done (migration runs only)

Every write is compare-and-set and no mark ever moves backwards (the EHR watermark and the PM snapshot run id order as
strings; load ids by their number: L1000 follows L999), so a repeat after a crash is a no-op for the marks already
written. migration_done comes last: when it is set, every other mark of the migration is. Logs carry names and ids only."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from oregon_sync.controller.items import Run

if TYPE_CHECKING:
    from oregon_sync.controller.service import StateStorePort

log = logging.getLogger(__name__)


def load_number(load_id: str) -> int:
    return int(load_id[1:])


def commit_run_marks(state: StateStorePort, run: Run, load_id: str | None) -> None:
    for name, value in sorted(run.pending_marks.items()):
        current = state.get_mark(name)
        if current is None or current < value:
            state.set_mark(name, value, current)
            log.info("mark_committed run=%s mark=%s", run.run_id, name)
    if load_id is not None:
        current = state.get_mark("last_load")
        if current is None or load_number(current) < load_number(load_id):
            state.set_mark("last_load", load_id, current)
            log.info("mark_committed run=%s mark=last_load load=%s", run.run_id, load_id)
    if run.phase == "migration" and state.get_mark("migration_done") is None:
        state.set_mark("migration_done", run.run_id, None)
        log.info("migration_done run=%s", run.run_id)
