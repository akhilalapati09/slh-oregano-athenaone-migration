"""The athena Internal Notes of files that belong to a visit document (ONA 12/24, Connie / Natalie; replaces the #33 text
'Related to <date> Progress Note' - ONA staff use 'Progress Note' for other documents):

    Related to <EMR visit type>: <PM appointment type(s)> <MM/DD/YYYY> - <file title or document summary>
    e.g. 'Related to Office Visit: Follow Up 05/02/2024 - NCV EMG report', 'Related to Office Procedure: Botox 06/10/2025'

    types = AppointmentTypes.from_csv(pm_e05_csv)      # PM_E05 (all appointments): PM id + date -> appointment types
    note = label(part_row, types)                      # pure; any non-visit row keeps its Internal Notes as they are

Visit types = encounter_scope.VISIT_TYPES (Office Visit, Telehealth, Office Procedure, Consult, Clinic Consult, Virtual Check
In) - the EMR type keeps ONA's own name. The appointment type comes from PM (the master for visits): every non-canceled
appointment of the patient on the document's date, in start-time order, each named once, joined by ' / '. No appointment
that day -> type and date only. Title = src_attachment_title (the file's own name), else the summary after ' - ' in the
EMR note. Cut to athena's 4,000 characters. The appointment file is patient data: read it, never log it.
The visit's own progress note (a typed-note PDF, extract_note_text row) is labelled as Natalie asked 12/24, without
'Related to' or a summary: 'Office Visit: Follow Up 05/02/2024'. Its category (Encounter Document) takes no Document
Label in athena, so the text goes in Internal Notes like the files'."""
from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path

from oregon_sync.common.encounter_scope import VISIT_TYPES
from oregon_sync.controller.row_hash import LoadError

APPOINTMENT_COLUMNS = ("Client Record Number", "Appointment Date", "Start Time", "Appointment Type", "Canceled")
MAX_NOTE_CHARS = 4000
NOTE = "Internal Notes/Description"
NOTE_FORMAT = "src_note_format"     # set only on extract_note_text rows (the visit note itself, not a file of it)
SOURCE = "pm_appointments"


class AppointmentTypes:
    """(PM patient id, MM/DD/YYYY) -> the appointment types of that day, in start-time order, each once."""

    def __init__(self, by_day: Mapping[tuple[str, str], tuple[str, ...]]):
        self._by_day = dict(by_day)

    def types(self, pm_id: str, date: str) -> tuple[str, ...]:
        return self._by_day.get((pm_id.strip(), date.strip()), ())

    @classmethod
    def from_csv(cls, path: Path) -> AppointmentTypes:
        days: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        with path.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            if not set(APPOINTMENT_COLUMNS) <= set(reader.fieldnames or ()):
                raise LoadError("APPOINTMENT_COLUMNS_MISSING", SOURCE)
            for row in reader:
                kind = (row["Appointment Type"] or "").strip()
                if not kind or (row["Canceled"] or "").strip().upper() == "Y":
                    continue
                key = ((row["Client Record Number"] or "").strip(), (row["Appointment Date"] or "").strip())
                days[key].append(((row["Start Time"] or "").strip(), kind))
        return cls({key: tuple(dict.fromkeys(kind for _start, kind in sorted(items))) for key, items in days.items()})


def _summary(note: str) -> str:
    _head, sep, tail = (note or "").partition(" - ")
    return tail.strip() if sep else ""


def label(row: Mapping[str, str], types: AppointmentTypes) -> str:
    note = row.get(NOTE, "") or ""
    doc_type = (row.get("src_doc_type") or "").strip()
    if doc_type not in VISIT_TYPES:
        return note
    date = (row.get("Document Date/Time") or "")[:10]
    kinds = " / ".join(types.types(row.get("Client Record Number 1", ""), date))
    if row.get(NOTE_FORMAT):                    # the visit's own progress note (typed-note PDF): exactly as ONA asked
        return f"{doc_type}: " + " ".join(p for p in (kinds, date) if p)
    title = (row.get("src_attachment_title") or "").strip() or _summary(note)
    text = f"Related to {doc_type}: " + " ".join(p for p in (kinds, date) if p) + (f" - {title}" if title else "")
    return text[:MAX_NOTE_CHARS]
