"""Batch planning and command scheduling for the controller: pure decisions, no I/O (time and command ids are injected).
plan_batches splits the run's patients into batches of steps; next_commands decides which extract commands to send now and
returns the updated batches to persist (each bumped once), so a restart from the stored state repeats nothing.

    batches = plan_batches("r1", patient_ids, with_attachments=True)                       # B0001, B0002, ... all planned
    commands, changed = next_commands(run, batches, time.time(), new_id, pm_ids, manifest_sha)
    # persist `changed` (store.put_batch(b, b.version - 1)) BEFORE sending `commands`
Step life cycle here: planned -> sent (new command id, one attempt); sent past RESEND_AFTER_S -> re-sent with the SAME id,
indefinitely and free of attempts (the agent's journal replays a finished command; agent liveness is not judged here); a
planned step that already used MAX_ATTEMPTS new-id sends -> failed. results.apply_result owns the other moves."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from oregon_sync.common.protocol import PROTOCOL_VERSION, Command
from oregon_sync.controller.controlfiles import sendable_pm_id
from oregon_sync.controller.items import STEPS, Batch, Run, bump

BATCH_SIZE = 500          # the agent's MAX_BATCH_IDS
MAX_IN_FLIGHT = 3         # batches holding a slot: any step sent or in OUTSIDE_WINDOW back-off
RESEND_AFTER_S = 3600     # a sent step older than this is re-sent with the same command id (no attempt counted)
MAX_ATTEMPTS = 3          # new-command-id sends per step (an OUTSIDE_WINDOW answer gives its attempt back)
WINDOW_RETRY_S = 900      # back-off of a step the agent refused with OUTSIDE_WINDOW

KIND = {"pm": "extract_pm", "ehr": "extract_ehr", "attachments": "extract_attachments"}


# ---- planning -----------------------------------------------------------------------------------------------------------------

def plan_batches(run_id: str, patient_ids: Iterable[int], size: int = BATCH_SIZE, with_attachments: bool = False) -> list[Batch]:
    """Sorted, de-duplicated ids in batches of `size` (1..BATCH_SIZE); every step planned, nothing sent, version 0."""
    if not 0 < size <= BATCH_SIZE:
        raise ValueError(f"batch size must be 1..{BATCH_SIZE}")
    ids = sorted(set(patient_ids))
    steps = ("pm", "ehr", "attachments") if with_attachments else ("pm", "ehr")
    return [
        Batch(run_id, f"B{n:04d}", tuple(ids[start:start + size]), {s: "planned" for s in steps}, {s: 0 for s in steps},
              {}, {}, 0)
        for n, start in enumerate(range(0, len(ids), size), start=1)
    ]


# ---- command builders (Strategy registry keyed by step) -----------------------------------------------------------------------

@dataclass(frozen=True)
class _Context:
    reference_batch_id: str
    pm_ids: Mapping[int, str | None]
    manifest_sha256: str | None


def _pm_patient_ids(batch: Batch, ctx: _Context) -> list[str]:
    """Normalised PM PatientIds of the batch in profile-id order; patients without a sendable one are left out (one bad id
    must not make the agent refuse the whole batch; the run counts them as invalid_pm_ids)."""
    return list(dict.fromkeys(pm for p in batch.patient_profile_ids if (pm := sendable_pm_id(ctx.pm_ids.get(p)))))


def _pm_params(batch: Batch, ctx: _Context) -> dict | None:
    return {"batch_id": batch.batch_id, "patient_profile_ids": list(batch.patient_profile_ids),
            "include_reference": batch.batch_id == ctx.reference_batch_id}


def _ehr_params(batch: Batch, ctx: _Context) -> dict | None:
    ids = _pm_patient_ids(batch, ctx)
    return {"batch_id": batch.batch_id, "pm_patient_ids": ids} if ids else None


def _attachments_params(batch: Batch, ctx: _Context) -> dict | None:
    ids = _pm_patient_ids(batch, ctx)
    if not ids:
        return None
    if ctx.manifest_sha256 is None:
        raise ValueError(f"batch {batch.batch_id} has an attachments step but no manifest_sha256 was given")
    return {"batch_id": batch.batch_id, "pm_patient_ids": ids, "manifest_sha256": ctx.manifest_sha256}


_PARAMS: dict[str, Callable[[Batch, _Context], dict | None]] = {
    "pm": _pm_params, "ehr": _ehr_params, "attachments": _attachments_params,
}  # None: nothing to extract for this batch


# ---- scheduling ---------------------------------------------------------------------------------------------------------------

def batch_order(batch_id: str) -> tuple[int, str]:
    """B0001 < B9999 < B10000 (ids are zero-padded, so shorter means lower)."""
    return len(batch_id), batch_id


def _holds_slot(batch: Batch) -> bool:
    """In flight: a step is sent, or planned with a sent_at (refused OUTSIDE_WINDOW, waiting out its back-off)."""
    return any(status == "sent" or (status == "planned" and step in batch.sent_at) for step, status in batch.steps.items())


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _schedule(run: Run, batch: Batch, now: float, new_id: Callable[[], str], ctx: _Context) -> tuple[list[Command], Batch]:
    """The commands due for one batch and the batch after sending them (unchanged object when nothing is due)."""
    steps, attempts = dict(batch.steps), dict(batch.attempts)
    command_ids, sent_at = dict(batch.command_ids), dict(batch.sent_at)
    commands: list[Command] = []
    for step in (s for s in STEPS if s in steps):
        status = steps[step]
        if status == "planned":
            if step in sent_at and now - sent_at[step] < WINDOW_RETRY_S:
                continue  # refused OUTSIDE_WINDOW: wait before asking again
        elif status != "sent" or now - sent_at[step] <= RESEND_AFTER_S:
            continue  # verified / failed / uploaded are final here; a sent step waits for its result until timed out
        params = _PARAMS[step](batch, ctx)
        if params is None:
            steps[step] = "verified"  # nothing to extract
            continue
        if status == "planned":
            if attempts.get(step, 0) >= MAX_ATTEMPTS:
                steps[step] = "failed"
                continue
            command_ids[step] = new_id()
            attempts[step] = attempts.get(step, 0) + 1
        # a timed-out sent step keeps its id and its attempt count: the agent journal replays a finished command for free
        if run.phase == "delta":
            params["phase"] = "delta"
        steps[step], sent_at[step] = "sent", now
        commands.append(Command(command_ids[step], run.run_id, KIND[step], params, _iso(now), PROTOCOL_VERSION))
    changed = (steps, attempts, command_ids, sent_at) != (batch.steps, batch.attempts, batch.command_ids, batch.sent_at)
    if not changed:
        return [], batch
    return commands, bump(replace(batch, steps=steps, attempts=attempts, command_ids=command_ids, sent_at=sent_at))


def next_commands(run: Run, batches: Sequence[Batch], now: float, new_id: Callable[[], str],
                  pm_ids: Mapping[int, str | None], manifest_sha256: str | None = None) -> tuple[list[Command], list[Batch]]:
    """Commands to send now and the changed batches to persist first (each version bumped once). `batches` must be ALL of the
    run's batches: the in-flight count and the reference-table batch (the lowest batch id) are taken from them.

    A batch holds an in-flight slot while any step is sent or waiting out an OUTSIDE_WINDOW back-off. A batch whose steps are
    all planned and that holds no slot starts (in batch-id order) only while fewer than MAX_IN_FLIGHT batches hold one; a
    batch holding a slot or partly done is never held back. Idempotent for a fixed `now`."""
    if not batches:
        return [], []
    ordered = sorted(batches, key=lambda b: batch_order(b.batch_id))
    ctx = _Context(ordered[0].batch_id, pm_ids, manifest_sha256)
    in_flight = sum(1 for b in ordered if _holds_slot(b))
    commands: list[Command] = []
    changed: list[Batch] = []
    for batch in ordered:
        fresh = all(status == "planned" for status in batch.steps.values()) and not _holds_slot(batch)
        if fresh and in_flight >= MAX_IN_FLIGHT:
            continue
        sent, updated = _schedule(run, batch, now, new_id, ctx)
        if updated is batch:
            continue
        commands += sent
        changed.append(updated)
        if fresh and _holds_slot(updated):
            in_flight += 1
    return commands, changed


# ---- predicates ---------------------------------------------------------------------------------------------------------------

def all_verified(batches: Iterable[Batch]) -> bool:
    """Every step of every batch verified (True for no batches)."""
    return all(status == "verified" for b in batches for status in b.steps.values())


def any_failed(batches: Iterable[Batch]) -> list[tuple[str, str]]:
    """(batch_id, step) of every failed step, in batch then step order."""
    return [(b.batch_id, s) for b in sorted(batches, key=lambda b: batch_order(b.batch_id)) for s in STEPS
            if b.steps.get(s) == "failed"]


def outstanding(batches: Iterable[Batch]) -> int:
    """Number of sent steps awaiting a result."""
    return sum(status == "sent" for b in batches for status in b.steps.values())
