"""When the service loop starts the next delta cycle (pure; service.Controller wires it to the marks and start_run).

    due(now, migration_done=True, active_status="delivered", started="2026-11-22T12:00:00Z", hours=24, request=None)
    -> "interval" | "requested" | None
    interval_hours(os.environ.get("SYNC_INTERVAL_HOURS"))   # 24 by default, 1..168, else ValueError

A delta is due only after the migration was approved (migration_done) and while no run is in progress (IN_PROGRESS: an
agent_unavailable run still owns the agent, an awaiting_approval run's load would make the next baseline ambiguous):
when the operator asked for one (`sync-now`: the sync_request mark is "pending:<time>" until the loop consumes it as
"done:<time>") or when `hours` have passed since the last delta run started (the delta_started mark; never: due now)."""
from __future__ import annotations

from datetime import UTC, datetime

from oregon_sync.controller.items import utc_iso

DEFAULT_HOURS = 24
MAX_HOURS = 168
IN_PROGRESS = ("planning", "extracting", "agent_unavailable", "loading", "building", "awaiting_approval")
PENDING, DONE = "pending:", "done:"


def iso(epoch: float) -> str:
    return utc_iso(epoch)


def _epoch(value: str) -> float:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def interval_hours(value: str | None) -> int:
    if value is None:
        return DEFAULT_HOURS
    text = value.strip()
    if not text.isdigit() or not 1 <= int(text) <= MAX_HOURS:
        raise ValueError(f"SYNC_INTERVAL_HOURS must be a whole number 1..{MAX_HOURS}")
    return int(text)


def due(now: float, migration_done: bool, active_status: str | None, started: str | None, hours: int,
        request: str | None) -> str | None:
    if not migration_done or active_status in IN_PROGRESS:
        return None
    if request is not None and request.startswith(PENDING):
        return "requested"
    if started is None or now - _epoch(started) >= hours * 3600:
        return "interval"
    return None
