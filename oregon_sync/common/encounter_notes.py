"""Stage 3 encounters, pure rules: the text of one athenaFlow visit note -> sections, note kind and one encounter of the v3
athena update flow (`encounters[]`, same shape as ecw_payload_transformer). No IO here - see encounter_build.

Sections come from the note TEXT (user 12/15). The structured form fields are not used: on 663 sample notes the only section
the text lacks is the review of systems from 2022, and athenaFlow holds no form values for it in 2022-2024 either.
ROS and exam are whole text, vitals are never filled (user 12/08). A heading that is not entered in athena (vitals,
medication lists ...) is still a boundary, so its text never spills into a wanted section; the encounter PDF keeps it all.

Note kinds (user 12/14) - every kind gives an encounter, so no visit is lost:
  SECTIONS    at least one athena section found
  PROCEDURE   Office Procedure without visit headings: diagnosis + the whole text as assessment (Decisions #31, to confirm)
  TEXT_ONLY   free text without headings: in the PDF only, sections empty
  ATTACHMENT  only a pointer to an attached file: that file becomes the encounter PDF
  EMPTY       fewer than MIN_TEXT characters"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

WANTED = ("reason_for_visit", "history_of_present_illness", "review_of_systems", "physical_findings", "assessment", "plan",
          "past_medical_surgical_history", "surgical_history", "social_history", "family_history")
KINDS = ("SECTIONS", "PROCEDURE", "TEXT_ONLY", "ATTACHMENT", "EMPTY")
PROCEDURE_TYPE = "Office Procedure"
MIN_TEXT = 50                          # characters, spaces not counted
SKIP, HEADER, VISIT_TYPE = "_skip", "_header", "visit_type"

# section -> the note headings that open it (frequency: Q14 12/08 and the 663 sample notes of 12/14)
HEADINGS = {
    "reason_for_visit": ("Chief Complaint", "Reason for Visit"),
    "history_of_present_illness": ("History of Present Illness", "Subjective", "Subjective History", "Subjective/Hx", "History"),
    "review_of_systems": ("Review of Systems",),
    "physical_findings": ("Physical Exam", "Physical Examination", "Examination", "Exam", "Neurologic Examination",
                          "Neurologic Exam", "Neurological Exam", "Neurological Examination", "General Exam", "Objective",
                          "Neuro-ophthalmic Exam"),
    "assessment": ("Impression & Recommendations", "Impression and Recommendations", "Impression", "Impression and Plan",
                   "Assessment", "Discussion and Recommendations", "Discussion"),
    "plan": ("Patient Instructions",),
    "past_medical_surgical_history": ("Past Medical History", "Past History", "Neurology Past History"),
    "surgical_history": ("Past Surgical History",),
    "social_history": ("Social History", "Social History Comments", "Risk Factors"),
    "family_history": ("Family History",),
    VISIT_TYPE: ("Visit Type",),
    # boundaries only; 'Orders:' / 'Future Orders:' under a problem stay in the assessment
    SKIP: ("Other Orders", "Vital Signs", "Multi-disciplinary Pain Assessment", "Medications at Start of Visit (verified)",
           "Current Medications (verified)", "Allergies (verified)", "Current Medications", "Current Allergies",
           "Medications Added to Medication List This Visit", "Medications Added or Changed to Medication List This Visit",
           "Complete Medication List (at conclusion of visit)", "Review of Records", "Investigations", "Check Orders Results",
           "Labs", "Prior Neurodiagnostic Testing", "External Attachment", "Patient profile", "Primary Provider",
           "Referring Provider", "Copy To"),
}
SECTION_OF = {h.lower(): key for key, names in HEADINGS.items() for h in names}
HEAD = re.compile(r"^\s*(" + "|".join(re.escape(h) for h in sorted(SECTION_OF, key=len, reverse=True)) + r")\s*(?::\s*(.*))?\s*$",
                  re.IGNORECASE)
# labels that start the exam when the note has no exam heading (2021+ notes: right after Vital Signs)
EXAM_START = re.compile(r"^\s*(Mental Status|Speech|Cranial Nerves|Strength|Motor|Motor Exam|Sensory|Sensation|Reflexes|"
                        r"Reflex Exam|Coordination|Station and Gait|Gait and Station|Gait|General Appearance|Neck)\s*:", re.IGNORECASE)
# an 'Impression' with one of these still to come is an imaging report quoted in the history, not the visit's assessment
IMAGING_IMPRESSION = "impression"
BEFORE_ASSESSMENT = frozenset({"history_of_present_illness", "review_of_systems", "physical_findings",
                               "past_medical_surgical_history", "surgical_history", "social_history", "family_history"})
PROBLEM = re.compile(r"^\s*Problem\s*#\s*\d+\s*:\s*(.+?)\s*$", re.MULTILINE)
PROCEDURE_DIAGNOSIS = re.compile(r"^\s*(?:Indication/)?Diagnosis\s*:[ \t]*(\S.*?)\s*$", re.MULTILINE | re.IGNORECASE)
ATTACHMENT_LINE = re.compile(r"^\s*(_+|(?:External Attachment|Type|Comment|Imported By)\s*:.*)\s*$", re.IGNORECASE)
VITAL_KEYS = ("weight", "height", "bmi", "temperature", "blood_pressure", "o2_saturation", "heart_rate")


class NoteSections(NamedTuple):
    sections: dict[str, str]           # WANTED keys and visit_type that hold text
    unplaced: str                      # text before the first heading: in no section, reported


def _heading(line: str) -> tuple[str, str, str] | None:
    """(heading in lower case, section key, text after the colon) when the line is a known heading."""
    m = HEAD.match(line)
    return (m.group(1).lower(), SECTION_OF[m.group(1).lower()], (m.group(2) or "").strip()) if m else None


def _opens_section(head: tuple[str, str, str], current: str, before_assessment: bool) -> bool:
    """False for a heading line that belongs to the section it stands in: the impression of a pasted imaging report, a
    'Vital signs: ...' line of a dictated exam, and 'History' with no text after it (a sub-heading of some procedure forms)."""
    name, _section, text = head
    if name == IMAGING_IMPRESSION:
        return not before_assessment
    if name == "vital signs":
        return not (text and current == "physical_findings")
    return name != "history" or bool(text)


def _history_out_of_reason(sections: dict[str, str]) -> dict[str, str]:
    """Some forms (2022+ and procedures) have no HPI heading: the history is typed under the chief complaint, whose first line
    is the reason. Sample of 12/15: every note without a history heading has this shape; with one, the reason is short."""
    reason, _, rest = sections.get("reason_for_visit", "").partition("\n")
    if not rest.strip() or sections.get("history_of_present_illness"):
        return sections
    return {**sections, "reason_for_visit": reason.strip(), "history_of_present_illness": rest.strip()}


def split_sections(text: str) -> NoteSections:
    """The note cut at its headings; a section met twice is joined in order."""
    lines = text.splitlines()
    heads = [_heading(line) for line in lines]
    last_before = max((i for i, h in enumerate(heads) if h and h[1] in BEFORE_ASSESSMENT), default=-1)
    found: dict[str, list[list[str]]] = defaultdict(list)
    key = HEADER
    found[key].append([])
    for i, (line, head) in enumerate(zip(lines, heads)):
        if head and _opens_section(head, key, i < last_before):
            key = head[1]
            found[key].append([head[2]] if head[2] else [])
        elif key in (SKIP, HEADER) and EXAM_START.match(line):
            key = "physical_findings"
            found[key].append([line.rstrip()])
        else:
            found[key][-1].append(line.rstrip())
    joined = {k: "\n".join(p for p in ("\n".join(b).strip() for b in blocks) if p) for k, blocks in found.items()}
    return NoteSections(_history_out_of_reason({k: v for k, v in joined.items() if v and k not in (SKIP, HEADER)}),
                        joined[HEADER])


def _size(text: str) -> int:
    return len("".join(text.split()))


def note_kind(doc_type: str, text: str, sections: Mapping[str, str]) -> str:
    """One of KINDS."""
    if any(sections.get(k) for k in WANTED):
        return "SECTIONS"
    own = "\n".join(line for line in text.splitlines() if not ATTACHMENT_LINE.match(line))
    if _size(own) < MIN_TEXT:
        return "ATTACHMENT" if "External Attachment" in text else "EMPTY"
    return "PROCEDURE" if doc_type == PROCEDURE_TYPE else "TEXT_ONLY"


def _diagnoses(doc_type: str, text: str, assessment: str, problems: Iterable[Mapping[str, str]]) -> list[str]:
    """The problem lines of the assessment, else a procedure's diagnosis lines, else the problems entered in the note."""
    found = PROBLEM.findall(assessment) or (PROCEDURE_DIAGNOSIS.findall(text) if doc_type == PROCEDURE_TYPE else [])
    return list(dict.fromkeys(found)) or [f"{r['Problem Note'] or r['src_code']} ({r['ICD-10 Codes'] or r['Problem Code']})"
                                          for r in problems if r["include_flag"] == "Y"]


def _notes(sec: Mapping[str, str], diagnoses: list[str]) -> dict[str, Any]:
    """The v3 encounterNotes sections. An empty ROS / exam keeps parsed {}: v3 BaseProcessor then marks it not applicable."""
    def raw(key: str) -> str:
        return sec.get(key, "")

    def free_text(key: str) -> dict[str, Any]:
        return {"raw": raw(key), "parsed": {"free text": raw(key)} if raw(key) else {}}

    def summary(key: str) -> dict[str, Any]:
        return {"raw": raw(key), "parsed": {"summary": raw(key)}}

    return {"reason_for_visit": {"raw": raw("reason_for_visit"), "parsed": raw("reason_for_visit")},
            "history_of_present_illness": summary("history_of_present_illness"),
            "review_of_systems": free_text("review_of_systems"), "physical_findings": free_text("physical_findings"),
            "assessment": {"raw": raw("assessment"), "parsed": diagnoses},
            "plan": {"raw": raw("plan"), "parsed": {"raw": raw("plan")}},
            **{k: summary(k) for k in ("past_medical_surgical_history", "surgical_history", "social_history", "family_history")}}


def _patient_info(row: Mapping[str, str]) -> dict[str, str]:
    """The v3 identity guard: PM patient id, 'LAST, FIRST', DOB, sex."""
    sex = row["Legal Sex"].strip().upper()
    return {"id": row["Client Record Number 1"].strip(), "name": f"{row['Last Name']}, {row['First Name']}".strip(", "),
            "dob": row["DOB"], "ssn": "", "age": "", "sex": "male" if sex.startswith("M") else "female" if sex.startswith("F") else ""}


def encounter(row: Mapping[str, str], text: str, addenda: Iterable[tuple[str, str]], problems: Iterable[Mapping[str, str]],
              provider: str) -> dict[str, Any]:
    """One encounter. row: the note's S09 columns; text: the note as readable text; addenda: (document id, text) in order;
    problems: the S01 rows entered in this note; provider: the printed provider (note owner)."""
    doc_type, when = row["src_doc_type"], row["Document Date/Time"]
    found = split_sections(text)
    kind = note_kind(doc_type, text, found.sections)
    sections = dict(found.sections)
    if kind == "PROCEDURE":
        sections["assessment"] = text.strip()
    has_sections = kind in ("SECTIONS", "PROCEDURE")
    diagnoses = _diagnoses(doc_type, text, sections.get("assessment", ""), problems) if has_sections else []
    return {
        "encounterDate": when.split(" ")[0], "catalogsId": None, "catalogType": "ENCNOTE", "description": doc_type.upper(),
        "encounterId": row["src_document_id"], "fileName": "", "presignedUrl": "",
        "encounterNotes": {
            "patient_info": _patient_info(row),
            "encounter_details": {"date": when, "provider": provider, "type": sections.get(VISIT_TYPE) or doc_type},
            "vitals": dict.fromkeys(VITAL_KEYS, ""),
            **_notes(sections, diagnoses),
            "provider_info": {"name": provider, "date": when},
            "tests": {"raw": "", "parsed": {}},
        },
        "source": {"note_kind": kind, "ehr_document_type": doc_type, "owner_pvid": row["src_owner_pvid"],
                   "signer_pvid": row["src_signer_pvid"], "location_id": row["src_location_id"],
                   "unplaced_text": found.unplaced if kind == "SECTIONS" else "",
                   "addenda": [{"document_id": i, "raw": t.strip()} for i, t in addenda if t.strip()]},
    }


# ---------- report ----------

REPORT_COLUMNS = ("pm_id", "document_id", "document_type", "date", "note_kind", "status", "reason", "empty_sections",
                  "unplaced_characters", "addenda", "dob", "sex", "department")


def sort_key(enc: Mapping[str, Any]) -> tuple[str, str, str, int]:
    when = enc["encounterNotes"]["encounter_details"]["date"]           # MM/DD/YYYY HH:MM
    return when[6:10], when[:5], when[11:], int(enc["encounterId"])


def report_line(row: Mapping[str, str], enc: Mapping[str, Any] | None, reason: str) -> dict[str, Any]:
    line = {"pm_id": row["Client Record Number 1"].strip(), "document_id": row["src_document_id"],
            "document_type": row["src_doc_type"], "date": row["Document Date/Time"], "status": "JSON" if enc else "FAILED",
            "reason": reason, "dob": row["DOB"], "sex": row["Legal Sex"], "department": row.get("Department", "")}
    if enc:
        source = enc["source"]
        line |= {"note_kind": source["note_kind"], "unplaced_characters": len(source["unplaced_text"]),
                 "empty_sections": " ".join(k for k in WANTED if not enc["encounterNotes"][k]["raw"]),
                 "addenda": len(source["addenda"])}
    return line
