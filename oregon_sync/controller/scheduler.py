"""When the service loop starts the next delta cycle (pure; service.Controller wires it to the marks and start_run).

    due(now, migration_done=True, active_status="delivered", started="2026-11-22T12:00:00Z", hours=24, request=None)
    -> "interval" | "requested" | None
    interval_hours(os.environ.get("SYNC_INTERVAL_HOURS"))   # 24 by default, 1..168, else ValueError

A delta is due only after the migration was approved (migration_done) and while no run is in progress (IN_PROGRESS: an
agent_unavailable run still owns the agent, an awaiting_approval run's load would make the next baseline ambiguous):
when the operator asked for one (`sync-now`: the sync_request mark is "pending:<time>", or "pending-full:<time>" for a
full-snapshot delta, until the loop clears it as "done:<time>" once the delta started) or when `hours` have passed since
the last delta run started (the active run's started_at when it is a delta - the active pointer always names the latest
run, so no separate mark can disagree with it; no delta yet: due now). A paused schedule (`pause-schedule`: the schedule
mark is "paused|<time>|<operator>" until `resume-schedule`) starts no interval delta; a sync-now request is still honoured
- that is how the final delta of a cutover freeze is taken."""
from __future__ import annotations

from datetime import UTC, datetime

DEFAULT_HOURS = 24
MAX_HOURS = 168
IN_PROGRESS = ("planning", "extracting", "agent_unavailable", "loading", "building", "awaiting_approval")
PENDING, PENDING_FULL, DONE = "pending:", "pending-full:", "done:"
PAUSED, ACTIVE = "paused", "active"


def is_paused(schedule: str | None) -> bool:
    return schedule is not None and schedule.startswith(PAUSED + "|")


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
        request: str | None, paused: bool = False) -> str | None:
    if not migration_done or active_status in IN_PROGRESS:
        return None
    if request is not None and request.startswith((PENDING, PENDING_FULL)):
        return "requested"
    if paused:
        return None
    if started is None or now - _epoch(started) >= hours * 3600:
        return "interval"
    return None
