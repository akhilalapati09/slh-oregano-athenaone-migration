"""Crash-safe journal of finished commands, so a duplicate SQS delivery is answered from the journal instead of re-run.
One JSON line per command ({"command_id", "result"}), appended and fsynced. It holds only encoded results, which by
protocol carry no patient data.

    journal = Journal(Path("state/journal.jsonl"))
    if (done := journal.get(command_id)) is None:
        journal.put(command_id, encoded_result)
A torn final line (crash mid-write, no newline yet) is discarded; any other undecodable line raises JournalError."""
from __future__ import annotations

import json
import os
from pathlib import Path


class JournalError(RuntimeError):
    pass


class Journal:
    def __init__(self, path: Path):
        self._path = path
        self._done: dict[str, str] = {}
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            self._load()

    def get(self, command_id: str) -> str | None:
        return self._done.get(command_id)

    def put(self, command_id: str, encoded_result: str) -> None:
        if self._done.get(command_id) == encoded_result:
            return
        line = json.dumps({"command_id": command_id, "result": encoded_result}, separators=(",", ":")) + "\n"
        with self._path.open("ab") as fh:
            fh.write(line.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        self._done[command_id] = encoded_result

    def _load(self) -> None:
        data = self._path.read_bytes()
        complete = data[: data.rfind(b"\n") + 1]
        for number, raw in enumerate(complete.splitlines(), start=1):
            self._done.update(self._parse(raw, number))
        if len(complete) != len(data):  # torn tail: its command was never acknowledged, so drop it before appending
            with self._path.open("r+b") as fh:
                fh.truncate(len(complete))
                fh.flush()
                os.fsync(fh.fileno())

    @staticmethod
    def _parse(raw: bytes, number: int) -> dict[str, str]:
        try:
            entry = json.loads(raw)
            command_id, result = entry["command_id"], entry["result"]
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise JournalError(f"unreadable journal line {number}") from exc
        if not isinstance(command_id, str) or not isinstance(result, str):
            raise JournalError(f"unreadable journal line {number}")
        return {command_id: result}
