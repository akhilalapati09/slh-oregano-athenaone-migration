"""Applies one agent Result to the run's batches: pure, no I/O (S3 checks come in through the injected `verify`).

    run, changed = apply_result(run, batches, result, lambda a: verify_artifact(s3, bucket, a))
    for batch in changed: store.put_batch(batch, batch.version - 1)
Only a result for a step that is currently sent, matched by command id, changes anything; everything else (bootstrap
commands, stale ids, duplicate or late deliveries, kind "unknown") is ignored, so re-delivered results are harmless.
A step becomes verified only when every artifact verifies; a retryable failure returns it to planned WITHOUT its command
id (the agent would replay the same bad result for the old id); OUTSIDE_WINDOW also gives the attempt back.
An ok/partial extract_pm or extract_ehr result with no artifacts is a retryable failure (they always write files)."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime

from oregon_sync.common.protocol import Artifact, Result
from oregon_sync.controller.items import Batch, Run, bump
from oregon_sync.controller.planner import KIND, RESEND_AFTER_S

PERMANENT_CODES = frozenset({"BAD_PARAMS", "MANIFEST_CHANGED"})  # retrying the same request cannot succeed
WINDOW_CODE = "OUTSIDE_WINDOW"
ALWAYS_PRODUCES_FILES = frozenset({"extract_pm", "extract_ehr"})  # header-only files at least


def _find(batches: Sequence[Batch], result: Result) -> tuple[Batch, str] | None:
    for batch in batches:
        for step, command_id in batch.command_ids.items():
            if command_id == result.command_id and batch.run_id == result.run_id and KIND.get(step) == result.kind:
                return batch, step
    return None


def _epoch(finished_at: str) -> float | None:
    try:
        parsed = datetime.fromisoformat(finished_at)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def _succeeded(result: Result, verify: Callable[[Artifact], str]) -> bool:
    if not result.artifacts and result.kind in ALWAYS_PRODUCES_FILES:
        return False
    return all(verify(a) == "verified" for a in result.artifacts)


def apply_result(run: Run, batches: Sequence[Batch], result: Result,
                 verify: Callable[[Artifact], str]) -> tuple[Run, list[Batch]]:
    """The run (unchanged) and the batch whose step `result` answers, updated and bumped once; [] when nothing changes.
    An exception from `verify` propagates with nothing changed (the caller retries the whole result later)."""
    found = _find(batches, result)
    if found is None:
        return run, []
    batch, step = found
    if batch.steps[step] != "sent":
        return run, []
    steps, attempts = dict(batch.steps), dict(batch.attempts)
    command_ids, sent_at = dict(batch.command_ids), dict(batch.sent_at)
    if result.status != "failed" and _succeeded(result, verify):
        steps[step] = "verified"
    elif result.status == "failed" and result.error_code in PERMANENT_CODES:
        steps[step] = "failed"
    else:
        steps[step] = "planned"
        del command_ids[step]
        previous = sent_at.pop(step)
        if result.status == "failed" and result.error_code == WINDOW_CODE:
            attempts[step] = max(0, attempts.get(step, 0) - 1)
            finished = _epoch(result.finished_at)  # agent clock: clamped so skew can neither skip nor stretch the back-off
            sent_at[step] = previous if finished is None else min(max(finished, previous), previous + RESEND_AFTER_S)
    return run, [bump(replace(batch, steps=steps, attempts=attempts, command_ids=command_ids, sent_at=sent_at))]
