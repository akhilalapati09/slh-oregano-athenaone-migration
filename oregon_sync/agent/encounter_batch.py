"""One batch of the saved encounter run: for its patients the agent itself picks the visit notes (encounter_scope), reads them,
and delivers each note's text and PDF (as extract_note_text does) and one encounter JSON per patient.

    ctx.job = build_job(ctx, state_dir)          # main.build_runtime; the loop calls ctx.job.step() when no command waits

S3, per batch under <client>/sync/<run>/batches/<batch>/: note_text/documents.csv.gz (one line per note part),
encounters/<PM patient id>_encounters.json, encounters/encounter_report.csv.gz (one line per note, JSON or FAILED with the
reason) and encounters/visit_notes_report.csv.gz (every listed document counted by type, year and decision, so nothing is left
out silently). control/encounter_status.json of the run: progress, counts only. PDFs and texts: the patient's document folder.
A lost connection raises (the batch is repeated); a fault of one note is reported and the batch goes on."""
from __future__ import annotations

import csv
import gzip
import json
import logging
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from oregon_sync.agent import handlers as h
from oregon_sync.agent.encounter_job import EncounterJob
from oregon_sync.agent.note_page import Location, provider_name
from oregon_sync.agent.note_text import note_text
from oregon_sync.agent.sources.ehr import EhrSourceError
from oregon_sync.agent.uploader import is_transient
from oregon_sync.common import keys
from oregon_sync.common.encounter_notes import REPORT_COLUMNS, encounter, report_line, sort_key
from oregon_sync.common.encounter_scope import PULL, decision
from oregon_sync.common.protocol import Item

log = logging.getLogger(__name__)

ENCOUNTERS = "encounters"
PROBLEMS_QUERY = "EHR_S01_problems"
SEGMENTS = ["S01", "S09"]
REPORT = (*REPORT_COLUMNS, "pdf_status", "pdf_reason", "pdf_missing")
Row = dict[str, str]




class SeenDocuments:
    """Which patient each note of a run was delivered for, so a note never lands in two charts (kept across restarts)."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def patient_of(self, run_id: str, document_id: str, patient: str) -> str:
        """The patient the note belongs to: the first one it was listed under, remembered from now on."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS seen (run TEXT, doc TEXT, patient TEXT, PRIMARY KEY (run, doc))")
            db.execute("DELETE FROM seen WHERE run <> ?", (run_id,))
            db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?, ?)", (run_id, document_id, patient))
            return db.execute("SELECT patient FROM seen WHERE run = ? AND doc = ?", (run_id, document_id)).fetchone()[0]


class EncounterJobInWindow(EncounterJob):
    """The job, working only inside the agent's window."""

    def __init__(self, ctx: h.AgentContext, *args: Any, **kwargs: Any) -> None:
        self._ctx = ctx
        super().__init__(*args, **kwargs)

    def step(self) -> bool:
        return h.in_window(self._ctx.now().time(), self._ctx.window) and super().step()


def build_job(ctx: h.AgentContext, state_dir: Path) -> EncounterJob:
    batch = EncounterBatch(ctx, SeenDocuments(state_dir / "encounter_seen.sqlite"))
    return EncounterJobInWindow(ctx, state_dir / "encounter_job", batch.run, _temporary, batch.publish)


def _temporary(exc: BaseException) -> bool:
    return is_transient(exc) or h._source_transient(exc)


def _rows(path: Path) -> Iterator[Row]:
    if not path.is_file():
        raise EhrSourceError("EHR_EXTRACT_FAILED", path.name.split("_")[1])
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        yield from csv.DictReader(fh)


class EncounterBatch:
    def __init__(self, ctx: h.AgentContext, seen: SeenDocuments) -> None:
        self._ctx, self._seen = ctx, seen
        self._places: dict[str, Location] | None = None            # read once per agent start

    def run(self, run_id: str, batch: Mapping[str, Any]) -> dict[str, int]:
        ctx, patients, batch_id = self._ctx, batch["patients"], batch["batch_id"]
        with h._work_dir(ctx.work_dir / f"encounters-{batch_id}") as work:
            with h._limits(ctx, h.EXTRACT_LIMITS):
                if self._places is None:
                    self._places = ctx.ehr.locations()
                ctx.ehr.extract(list(patients), work / "ehr", SEGMENTS)
            listed = list(_rows(work / "ehr" / f"{h.NOTE_QUERY}.csv.gz"))
            problems: dict[str, list[Row]] = defaultdict(list)
            for row in _rows(work / "ehr" / f"{PROBLEMS_QUERY}.csv.gz"):
                problems[row["src_entered_in_document"]].append(row)
            return self._deliver(run_id, batch_id, patients, listed, problems, work)

    def publish(self, status: dict[str, Any]) -> None:
        """Progress for the operator: counts and codes only."""
        with h._work_dir(self._ctx.work_dir / "encounters-status") as work:
            path = work / "encounter_status.json"
            path.write_text(json.dumps(status, indent=1), encoding="utf-8")
            h._upload(self._ctx, path, keys.part_key(self._ctx.client, status["run_id"], h.RUN_BATCH, "control", path.name), 1)

    def _deliver(self, run_id: str, batch_id: str, patients: Mapping[str, list[str] | None], listed: list[Row],
                 problems: Mapping[str, list[Row]], work: Path) -> dict[str, int]:
        ctx = self._ctx
        wanted, left_out, excluded = _choose(patients, listed)
        header = list(listed[0]) if listed else []
        names = {r["src_signer_pvid"]: r["src_signed_by"] for r in listed if r["src_signer_pvid"] and r["src_signed_by"]}
        counts: dict[str, int] = {"uploaded": 0, "rejected": 0, "failed": 0, "rows": 0, "print_failed": 0, "pdf": 0,
                                  "pdf_failed": 0, "pdf_rejected": 0}
        items: list[Item] = []
        lines: list[list[str]] = []
        report: list[dict[str, Any]] = []
        encounters: dict[str, list[dict[str, Any]]] = defaultdict(list)
        files = work / "files"
        files.mkdir()
        for row in wanted:
            patient, doc_id = row["Client Record Number 1"].strip(), row["src_document_id"]
            enc, reason, cells = None, "", {}
            if self._seen.patient_of(run_id, doc_id, patient) != patient:
                reason = "DOCUMENT_TWO_PATIENTS"
            else:
                try:
                    texts, cells = h.move_note(ctx, row, header, True, names, self._places or {}, files, counts, items, lines)
                    enc = _encounter(row | cells, texts, problems.get(doc_id, []), names)
                    encounters[patient].append(enc)
                except Exception as exc:  # noqa: BLE001 - one bad note must not stop the batch; code only, its text may be PHI
                    if _temporary(exc):
                        raise
                    code = getattr(exc, "code", "")
                    reason = code if isinstance(code, str) and code else f"BUILD_ERROR:{type(exc).__name__}"
            report.append(report_line(row, enc, reason) | {c: cells.get(c, "") for c in REPORT[len(REPORT_COLUMNS):]})

        def key(name: str) -> str:
            return keys.part_key(ctx.client, run_id, batch_id, ENCOUNTERS, name)

        if lines:
            h.write_note_lines(ctx, run_id, batch_id, work, header, lines)
        for patient, done in encounters.items():
            path = work / "encounters.json"
            path.write_bytes(json.dumps({"encounters": sorted(done, key=sort_key)}, indent=2).encode())
            h._upload(ctx, path, key(f"{patient}_encounters.json"), len(done))
        self._table(work, key, "encounter_report.csv.gz", REPORT, ([line.get(c, "") for c in REPORT] for line in report))
        self._table(work, key, "visit_notes_report.csv.gz", ("document_type", "year", "decision", "documents"),
                    ((*what, n) for what, n in sorted(left_out.items())))
        built = sum(map(len, encounters.values()))
        return {**counts, "notes": len(wanted), "json": built, "json_failed": len(wanted) - built, "excluded": excluded,
                "patients_with_notes": len(encounters), "listed": len(listed)}

    def _table(self, work: Path, key: Any, name: str, header: Iterable[str], rows: Iterable[Any]) -> None:
        h._upload(self._ctx, work / name, key(name), h._write_csv_gz(work / name, list(header), rows))


def _choose(patients: Mapping[str, list[str] | None], listed: list[Row]) -> tuple[list[Row], Counter[tuple[str, str, str]], int]:
    """(notes to deliver, every listed document by type / year / decision, chosen documents that are out of scope). A patient
    without chosen documents gets every visit note; a chosen document only has to be signed and the practice's own."""
    wanted: dict[tuple[str, str], Row] = {}
    report: Counter[tuple[str, str, str]] = Counter()
    for row in listed:
        patient = row["Client Record Number 1"].strip()
        chosen = patients.get(patient)
        what = decision(row)
        if chosen is not None:
            in_scope = row["src_status"] == "S" and row["practice_owned"] in h.IN_SCOPE_OWNERS
            what = "NOT_CHOSEN" if row["src_document_id"] not in chosen else PULL if in_scope else "NOT_IN_SCOPE"
        report[(row["src_doc_type"], row["Document Date/Time"][6:10] or "no date", what)] += 1
        if what == PULL:
            wanted.setdefault((patient, row["src_document_id"]), row)
    asked = sum(len(set(docs)) for docs in patients.values() if docs is not None)
    return list(wanted.values()), report, max(0, asked - len(wanted)) if asked else 0


def _encounter(row: Row, texts: list[tuple[str, str]], problems: list[Row], names: Mapping[str, str]) -> dict[str, Any]:
    if texts and texts[0][0] != row["src_document_id"]:
        raise EhrSourceError("NOTE_PART_MISSING", "S10")
    readable = [(part, note_text(raw)) for part, raw in texts] or [(row["src_document_id"], "")]
    return encounter(row, readable[0][1], readable[1:], problems, provider_name(row, names))
