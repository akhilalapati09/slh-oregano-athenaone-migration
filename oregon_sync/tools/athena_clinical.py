"""Stage 2 of the athenaOne migration: the EHR clinical extract CSVs (EHR_S00..S08, written by ehr_bridge/clinical_extract.py)
-> athena import files, one CSV per spec (exact spec headers and order), plus two count-only reports.

    py -m oregon_sync.tools.athena_clinical build --in <folder>[,<folder>...] --out <folder> [--extraction-date MM/DD/YYYY]

Input: each --in folder is one batch (or a parent whose sub-folders are the batches) of <query key>.csv / .csv.gz files:
EHR_S00_patient_scope, EHR_S01_problems, EHR_S02_medications, EHR_S03_allergies, EHR_S04_immunizations, EHR_S05_vitals_A,
EHR_S06_social_history_A, EHR_S07_family_history, EHR_S08_surgical_history. The lookup outputs EHR_S05_vitals_B /
EHR_S06_social_history_B (no patients) are ignored; any other EHR_* key is refused. The same key in several batches is
concatenated; a patient (EHR MRN) found in two batches stops the build (nothing written).
Output (--out): Problems, Medication, Allergies, Immunization, Vitals, Surgicalhistory, Notesfield .csv (PHI - athena import
files) + reconciliation.csv and defaults.csv (counts only, no patient data). Every row is matched on
Record Number Category 1 = 'Legacy EHR ID', Client Record Number 1 = EHR MRN (src_ehr_mrn). No date window: full history.
Rows that cannot be valid structured rows go to the matching Notesfield section: ONE note per patient per section (athena
appends re-imports), items newest first, one per line with their date, <= 4000 characters. Same input -> byte-identical
output. Nothing here prints or logs row contents; errors carry a code and counts only."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import itertools
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import date
from functools import lru_cache
from pathlib import Path

from oregon_sync.tools import vaccine_crosswalk
from oregon_sync.tools.ona_scope import OnaScope, ScopeError, read_billed, read_users

RECORD_CATEGORY = "Legacy EHR ID"
NOTE_MAX = 4000
STAGING = "_building"
csv.field_size_limit(max(csv.field_size_limit(), 1 << 24))   # raise only: other modules may need more

_PATIENT = ("Patient ID", "Last Name", "First Name", "Middle Name")
_CONTACT = ("DOB", "SSN", "Address", "Address Line 2", "City", "State", "ZIP Code", "Home Phone", "Work Phone", "Mobile Phone")
_MATCH = ("Record Number Category 1", "Client Record Number 1")

# Copied from the athena specs (C:\Users\lovin\Akhil\Jobs\Nimbus\SpecFiles, sheet "Headers - <Name>"); a test re-reads them.
PROBLEMS_HEADERS = (*_PATIENT, "Sex", *_CONTACT, "Problem Code Type", "Problem Code", "ICD-10 Codes", "Laterality",
                    "Start Date", "Status", "Problem Note", "End Date", "Extraction Date", "Delete Y/N", *_MATCH)
MEDICATION_HEADERS = (*_PATIENT, "Legal Sex", *_CONTACT, "Medication Name", "Medication ID", "Concept Type", "Sig",
                      "Fill Date", "Start Date", "Stop Date", "Stop Reason", "Status", "Note", "Extraction Date", *_MATCH)
ALLERGIES_HEADERS = (*_PATIENT, "Legal Sex", *_CONTACT, "Allergy Code", "Allergy Concept Type", "Allergy Name", "Onset Date",
                     "Allergy Status", "Notes", "Extraction Date", "Allergy Reaction 1", "Allergy Reaction Severity 1", *_MATCH)
IMMUNIZATION_HEADERS = (*_PATIENT, "Legal Sex", *_CONTACT, "Genus ID", "Genus Name", "Concept Type", "Administered Date",
                        "Vaccinator", "Route", "Vaccine Site", "Lot Number", "Manufacturer of the Vaccine", "Expiration Date",
                        "Extraction Date", "Amount", "Units", "Date on VIS", "VIS Given", *_MATCH)
VITALS_HEADERS = (*_PATIENT, "Legal Sex", *_CONTACT, "Vital Name", "Value", "Units", "Type One", "Type Two", "Type Three",
                  "Date Recorded", "Time Recorded", *_MATCH)
SURGICALHISTORY_HEADERS = (*_PATIENT, "Sex", *_CONTACT, "Procedure Code Type", "Procedure", "Surgery Date", "Note", *_MATCH)
NOTESFIELD_HEADERS = (*_PATIENT, "Legal Sex", *_CONTACT, "Section Name", "Notes", "Note Date", *_MATCH)

SPEC_HEADERS = {"Problems": PROBLEMS_HEADERS, "Medication": MEDICATION_HEADERS, "Allergies": ALLERGIES_HEADERS,
                "Immunization": IMMUNIZATION_HEADERS, "Vitals": VITALS_HEADERS, "Surgicalhistory": SURGICALHISTORY_HEADERS,
                "Notesfield": NOTESFIELD_HEADERS}
SPEC_FILES = {"Problems": "Problems Specifications (3).xlsx", "Medication": "Medication Specifications.xlsx",
              "Allergies": "Allergies Specifications.xlsx", "Immunization": "Immunization Specifications.xlsx",
              "Vitals": "Vitals Specifications.xlsx", "Surgicalhistory": "Surgicalhistory Specifications.xlsx",
              "Notesfield": "Notesfield Specifications.xlsx"}
STRUCTURED_TARGETS = ("Problems", "Medication", "Allergies", "Immunization", "Vitals", "Surgicalhistory")
# Output file stem -> spec target. athena spec (Medication, Common Issues): historical medications must be imported before
# active ones, in two separate files - the number in the name is the load order.
OUTPUT_FILES = {"Problems": "Problems", "Medication_1_historical": "Medication", "Medication_2_active": "Medication",
                "Allergies": "Allergies", "Immunization": "Immunization", "Vitals": "Vitals",
                "Surgicalhistory": "Surgicalhistory"}

NOTE_SECTIONS = frozenset({"ALLERGY", "FAMILYHISTORY", "MEDICATIONLIST", "OBHISTORY", "GYNHISTORY", "PASTMEDICALHISTORY",
                           "HISTORICALPREGNANCY", "PROBLEMLIST", "PROVIDERLIST", "SOCIALHISTORY", "SURGICALHISTORY",
                           "VACCINELIST", "BIRTHHISTORY", "PRENATALHISTORY", "PERSONALINFO"})
VITAL_NAMES = frozenset({"Blood Pressure", "Body Surface Area", "Head Circumference", "BMI", "Height", "O2 Saturation",
                         "Pulse Rate", "Respiration Rate", "Waist Circumference", "Weight", "Level of Consciousness",
                         "Pain Scale", "Temperature", "Visual Acuity Test OD", "Visual Acuity Test OS", "Visual Acuity Test OU",
                         "Heart Rate", "Notes", "Birth Length", "Birth Weight"})

# ---------- spec validation tables (Header Details sheets)
_REQUIRED = {"Problems": ("Problem Code Type", "Problem Code"), "Medication": ("Medication ID", "Concept Type"),
             "Allergies": ("Allergy Code", "Allergy Concept Type"),
             "Immunization": ("Genus ID", "Concept Type", "Administered Date"),
             "Vitals": ("Vital Name", "Value", "Date Recorded"), "Surgicalhistory": ("Procedure Code Type", "Procedure")}
_ALLOWED = {
    "Problems": {"Problem Code Type": {"SNOMED", "ICD-10"},
                 "Status": {"acute", "chronic", "active", "inactive", "resolved", ""}},
    "Medication": {"Concept Type": {"NDC", "RxNorm_ID", "FDB_Medication_ID", "FDB_Medication_Name_ID"},
                   "Status": {"0", "1", ""}},
    "Allergies": {"Allergy Concept Type": {"NDC", "FDB_Allergen_Group", "FDB_Medication_Name_ID", "RxNorm_ID",
                                           "FDB_Hierarchical_Ingredient_Code_Sequence_Number"},
                  "Allergy Status": {"0", "1", ""}},
    "Immunization": {"Concept Type": {"CVX", "CPT"}},
    "Vitals": {"Vital Name": VITAL_NAMES},
    "Surgicalhistory": {"Procedure Code Type": {"CPT", "SNOMED"}},
}
_DATES = {"Problems": ("Start Date", "End Date"), "Medication": ("Fill Date", "Start Date", "Stop Date"),
          "Allergies": ("Onset Date",), "Immunization": ("Administered Date", "Expiration Date", "Date on VIS", "VIS Given"),
          "Vitals": ("Date Recorded",), "Surgicalhistory": ("Surgery Date",)}
_UNIT_REQUIRED = {"Weight": "weight", "Height": "length", "Head Circumference": "length", "Waist Circumference": "length",
                  "Temperature": "temperature"}
_UNITS = {
    "weight": {"lb": "lbs", "lbs": "lbs", "pound": "lbs", "pounds": "lbs", "#": "lbs", "kg": "kg", "kgs": "kg",
               "kilogram": "kg", "kilograms": "kg", "oz": "oz", "ounce": "oz", "ounces": "oz", "g": "g", "gm": "g",
               "gram": "g", "grams": "g"},
    "length": {"in": "in", "inch": "in", "inches": "in", '"': "in", "cm": "cm", "m": "m", "ft": "ft", "feet": "ft"},
    "temperature": {"f": "F", "fahrenheit": "F", "c": "C", "celsius": "C"},
}
# exclude_reason texts the queries emit for include_flag N rows that do NOT go to Notesfield -> stable codes
_QUERY_REASONS = {"removed - entered in error": "ENTERED_IN_ERROR",
                  "value not numeric / bp half missing": "VITAL_VALUE_NOT_NUMERIC",
                  "note filed in error": "NOTE_FILED_IN_ERROR"}      # entered in a note later marked Filed in Error
# PROBLEM.QUALIFIER (mixed case in the database: 'Dx of', 'Hx of', 'Fh of', 'S/P', '? of', 'R/O'), compared without
# spaces / punctuation except '?'
_QUALIFIERS = {**dict.fromkeys(("", "DXOF"), "STRUCTURED"),
               **dict.fromkeys(("RO", "ROOF", "RULEOUT", "RULEDOUT", "RULEOUTOF", "?", "?OF", "QUESTIONOF"), "RULE_OUT"),
               **dict.fromkeys(("HXOF", "HO", "HISTORYOF"), "HISTORY_OF"),
               **dict.fromkeys(("SXOF", "SYMPTOMSOF", "HOSPFOR", "HOSPITALIZEDFOR", "RISKOF", "RISKFOR"), "HISTORY"),
               "FHOF": "FH", "SP": "SP"}

# The extract pulls every item (raw); only these migrate - client 12/02 "social history YES BUT BASICS", 12/03 same
# for surgical history. Our proposal pending client confirmation: change here and rebuild, no new pull needed.
SOCIAL_BASICS = frozenset({"SMOK STATUS", "TOBACCO USE", "ORALTOBACUSE", "VAPE_USE", "ALCOHOL USE", "ETOH USE",
                           "DRUG USE", "MARITAL STAT", "OCCUPATION#1"})
SURGICAL_BASICS = frozenset({"PAST SURG HX", "PMH SURGERY", "SURG COMM", "SUR PROCNAME", "DATEOFSURG"})  # + S/P problems

STRUCTURED, NOTE, EXCLUDED = "structured", "note", "excluded"


class BuildError(Exception):
    """A stop with a stable code (alerting / operator keys on it) and a count-only detail - never row contents."""
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code


@dataclass(frozen=True)
class NoteItem:
    section: str
    date: str           # MM/DD/YYYY or "" (undated)
    kind: str           # "" = clinical date, "entered" = database entry date used because no clinical date
    label: str
    text: str
    item: str = ""      # what the line is about (social history: src_obs_name) - LATEST_ONLY_SECTIONS keep its newest line


@dataclass(frozen=True)
class Outcome:
    kind: str
    target: str = ""
    data: dict[str, str] = field(default_factory=dict)
    note: NoteItem | None = None
    reason: str = ""
    defaults: tuple[str, ...] = ()
    also_note: bool = False         # a structured row whose note is written too (details athena has no value for)


@dataclass(frozen=True)
class Default:
    id: str
    data_type: str
    rule: str
    reason: str
    otherwise: str


DEFAULTS = (
    Default("ALL_MATCH_KEY", "all", "Every output row matches the patient on Record Number Category 1 = 'Legacy EHR ID' and "
            "Client Record Number 1 = the EHR MRN (the queries' 'Legacy Patient ID' + PM id is replaced)",
            "decision 1", "patients would be matched on another legacy ID; all files rebuilt"),
    Default("T0_CREATED_CUTOFF", "all", "Rows created in athenaFlow after the --created-cutoff date are held for the T1 "
            "catch-up load (reason CREATED_AFTER_CUTOFF); they keep their current values", "user 2026-12-09: T0 = data "
            "created up to 11/30/2026, the newest records are the ones still being changed", "they would load in T0"),
    Default("T0_NO_CREATED_DATE", "all", "With a --created-cutoff, rows that carry no created date (vitals without one, "
            "social / family / surgical history) stay in T0", "plan 2026-12-09 section 3", "they would be held for T1"),
    Default("T0_DATED_AFTER_CUTOFF", "all", "With a --created-cutoff, rows with no created date (vitals, social / family / "
            "surgical history) whose own date (Date Recorded / Note Date / Surgery Date) is after the cutoff are held for the T1 "
            "catch-up load (reason DATED_AFTER_CUTOFF)", "user 2026-12-16: 584 history notes held entries dated 12/01-12/09",
            "those entries would load in T0, after the cutoff the client was told"),
    Default("ALL_NO_EHR_ID", "all", "Rows without an EHR MRN are excluded (reason NO_EHR_ID)", "decision 1",
            "those rows would need another match key"),
    Default("ALL_PM_DEMOGRAPHICS", "all", "Last / first / middle name, DOB and sex come from the Stage 1 PM patient file "
            "(demographicsmatch, by Legacy Patient ID), not from the EHR", "user 2026-12-04: patients, insurance and "
            "appointments come from PM only", "the EHR chart's own name / DOB / sex would be used"),
    Default("ALL_NOT_IN_PM_LOAD", "all", "Rows of a patient who is not in the Stage 1 PM patient file are excluded "
            "(reason NOT_IN_PM_LOAD): athena would have no patient to attach them to", "user 2026-12-04 (PM is the master)",
            "those patients would need a PM record first"),
    Default("ALL_FULL_HISTORY", "all", "No date window: every row of every date is used", "decision 2 (README D1)",
            "a date filter would be added and older rows excluded"),
    Default("NOTE_ONE_PER_SECTION", "notes", "All of a patient's items for one Notesfield section are combined into ONE "
            "note, one item per line, newest first, each line starting with its date", "decision 3 (athena appends "
            "re-imported notes)", "one note per item (re-imports would duplicate)"),
    Default("NOTE_TRUNCATED", "notes", "A combined note over 4000 characters keeps the newest whole lines and ends with "
            "'[list shortened: N more items in the legacy record]'", "Notesfield spec: Notes max 4000 characters",
            "the oldest items would need another home (document) or a longer limit"),
    Default("NOTE_DATE_ENTERED", "notes", "An item without a clinical date (onset / start / given) is dated with its "
            "database entry date, shown as '(entered)'", "decision 3 (every line dated)", "such lines would show 'date "
            "unknown'"),
    Default("NOTE_DATE_UNKNOWN", "notes", "An item with no date at all is listed last as 'date unknown'", "decision 3",
            "another date source would be needed"),
    Default("NOTE_DATE_FALLBACK", "notes", "A note whose items all lack a date gets the extraction date as Note Date",
            "Notesfield spec: blank Note Date defaults to the import day", "another date would be chosen"),
    Default("VALIDATION_TO_NOTE", "all", "A structured row failing the spec check (required field, MM/DD/YYYY date, allowed "
            "code type / status) goes to its Notesfield section", "decision 5", "such rows would be excluded instead"),
    Default("VALIDATION_EXCLUDED", "vitals", "A vitals row failing the spec check is excluded (no vitals Notesfield "
            "section)", "decision 5", "such rows would need another home"),
    Default("PRB_CODE_SNOMED", "problems", "Problem Code Type SNOMED when the problem has a SNOMED code (ICD-10 kept in "
            "ICD-10 Codes)", "#27: as the earlier athena Problems load (09/2026: SNOMED + ICD-10 Codes on every row); "
            "spec: SNOMED recommended", "ICD-10 would be sent as the code"),
    Default("PRB_CODE_ICD10", "problems", "Problem Code Type ICD-10 when there is no SNOMED code", "decision 4 / #27",
            "these problems would go to the PROBLEMLIST note"),
    Default("PRB_UNCODED_NOTE", "problems", "Problems with no SNOMED or ICD-10 code go to the PROBLEMLIST note",
            "decision 4 / README D3", "they would be excluded"),
    Default("SOC_BASICS_ONLY", "social history", "Only the basic social-history items migrate (SOCIAL_BASICS: tobacco, "
            "alcohol, drug use, marital status, occupation); the rest of the raw pull is SOCIAL_NOT_BASIC",
            "client 12/02: social history YES BUT BASICS", "every pulled item would go to the SOCIALHISTORY note"),
    Default("SRG_BASICS_ONLY", "surgical history", "Only the basic past-surgical-history observations migrate "
            "(SURGICAL_BASICS) plus every S/P problem; the rest of the raw pull is SURGICAL_NOT_BASIC",
            "client 12/03 (user): basics, as for social history", "every pulled item would go to the SURGICALHISTORY note"),
    Default("PRB_RULED_OUT_EXCLUDED", "problems", "Problems qualified rule out / ruled out / question of, and problems "
            "removed with stop reason 'ruled out', are not migrated (PROBLEM_RULED_OUT)", "client 12/02: ruled out - "
            "NO, don't migrate", "they would go to the PROBLEMLIST note"),
    Default("PRB_HISTORY_OF_STRUCTURED", "problems", "Coded problems qualified history of load as structured problems "
            "with their status (active unless inactive / resolved); the qualifier stays in Problem Note",
            "client 12/02: history of - YES, migrate as active", "they would go to the PASTMEDICALHISTORY note"),
    Default("PRB_HISTORY_NOTE", "problems", "Problems qualified symptoms of / hospitalized for / risk of go to the "
            "PASTMEDICALHISTORY note with the qualifier text", "decision 4 (client 12/02 decided 'history of' only)",
            "they would load as structured problems or into PROBLEMLIST"),
    Default("PRB_QUALIFIER_UNKNOWN_NOTE", "problems", "Problems with a qualifier not in the known list go to the "
            "PROBLEMLIST note (never a structured problem on an unknown qualifier)", "decision 3 (safety net)",
            "they would load as structured problems"),
    Default("PRB_INACTIVE_STRUCTURED", "problems", "Inactive / resolved problems load as structured with status inactive / "
            "resolved (+ End Date when known)", "decision 4 / spec Status values", "they would go to the note or be "
            "excluded"),
    Default("PRB_REMOVED_EXCLUDED", "problems", "Problems REMOVED from the list (query include_flag ASK) are not migrated "
            "(PROBLEM_REMOVED)", "C6, 12/16: 'If they have removed a problem, don't migrate it'", "they would load as "
            "inactive / resolved"),
    Default("PRB_END_DATE_LAST_CHANGED", "problems", "Inactive / resolved problems without an End Date get the date the problem "
            "was last changed in athenaFlow", "C5, 12/16 (athena stamps the import day on a blank End Date)", "End Date would be "
            "the import day"),
    Default("PRB_ONA_ENTERED", "problems", "Problems entered at an ONA location or by an ONA user migrate", "C1", "-"),
    Default("PRB_ONA_BILLED", "problems", "Problems another practice entered migrate when ONA billed the same ICD-10 category "
            "for the patient in PM", "C1", "only problems entered by ONA would migrate"),
    Default("PRB_OTHER_PRACTICE_EXCLUDED", "problems", "Problems neither entered nor billed by ONA are not migrated "
            "(PROBLEM_OTHER_PRACTICE), notes included", "C1", "every practice's problems would migrate"),
    Default("MED_ONA_ENTERED", "medications", "Medications entered at an ONA location or by an ONA user migrate, active or not",
            "C2, 12/16", "-"),
    Default("MED_OTHER_PRACTICE_ACTIVE", "medications", "Active medications of other practices migrate", "C2, 12/16 (safety: "
            "interaction checks)", "only ONA's medications would migrate"),
    Default("MED_OTHER_PRACTICE_EXCLUDED", "medications", "Stopped medications of other practices are not migrated "
            "(MEDICATION_OTHER_PRACTICE_INACTIVE), notes included", "C2, 12/16", "every practice's history would migrate"),
    Default("MED_RXNORM", "medications", "Medications with an RxNorm code load with Concept Type RxNorm_ID",
            "decision 4 / S02 R3", "another code type would be used"),
    Default("MED_NDC", "medications", "Medications without RxNorm but with an 11-digit NDC load with Concept Type NDC",
            "decision 4 / S02 R3", "they would go to the MEDICATIONLIST note"),
    Default("MED_UNCODED_NOTE", "medications", "Medications without RxNorm / NDC go to the MEDICATIONLIST note",
            "decision 4 / S02 R3", "they would be excluded"),
    Default("MED_SUPPLY_NOTE", "medications", "Supplies / equipment go to the MEDICATIONLIST note", "S02 R6 / README D4",
            "they would load as structured medications"),
    Default("MED_INACTIVE", "medications", "Stopped and removed medications load as inactive (Status 0)",
            "decision 4 / client answer D1 2026-11-26", "they would be excluded"),
    Default("MED_STOP_REASON_BLANK", "medications", "Stop Reason left blank: EMR stop reason codes are not mapped to "
            "athena's list yet", "S02 R5 / README D4", "a code map would fill Stop Reason"),
    Default("ALG_CODED", "allergies", "Allergies with a code (NDC, as the query emits) load as structured", "decision 4",
            "they would go to the ALLERGY note"),
    Default("ALG_UNCODED_NOTE", "allergies", "Allergies without a code athena accepts go to the ALLERGY note",
            "decision 4 / README D5", "they would be excluded or coded by name match"),
    Default("ALG_REMOVED_EXCLUDED", "allergies", "Allergies REMOVED from the list (query include_flag ASK) are not "
            "migrated (ALLERGY_REMOVED); entered in error stays out as before", "client decision #25: don't migrate",
            "they would go to the ALLERGY note labelled 'removed'"),
    Default("ALG_INACTIVE_STRUCTURED", "allergies", "Stopped coded allergies load as structured with Allergy Status 0",
            "S03 R2", "they would go to the note"),
    Default("ALG_REACTION_FLAGS_IN_NOTES", "allergies", "The EMR reaction flags (Rash, GI, ...) are added to the allergy "
            "Notes as 'Reactions (legacy): ...'; Allergy Reaction 1 stays blank", "S03 R4 (flags not mapped to athena's "
            "reaction list)", "a map to athena reactions would fill Allergy Reaction 1..n"),
    Default("ALG_NKDA_NOTE", "allergies", "The chart's 'no known drug allergies' flag becomes an ALLERGY note line",
            "Allergies spec: NKDA cannot be imported", "the flag would not be migrated"),
    Default("IMM_STRUCTURED", "immunizations", "Given vaccines with a CVX / CPT code and an administered date load as "
            "structured", "decision 4 / README D6", "-"),
    Default("IMM_PATIENT_REPORTED", "immunizations", "Patient-reported (historical) doses are loaded like given doses",
            "S04 R5 / README D6", "they would go to the VACCINELIST note or be excluded"),
    Default("IMM_VACCINATOR_BLANK", "immunizations", "Vaccinator is blank on patient-reported doses", "C4, 12/16 (the source "
            "holds the user who typed the entry, not who gave the dose)", "the entering user would show as the vaccinator"),
    Default("IMM_CROSSWALK", "immunizations", "Route / site / units rewritten to athena's values", "C3, 12/14",
            "athena would raise mapping errors"),
    Default("IMM_UNMAPPED_TO_NOTE", "immunizations", "A route / site / units value without an athena value of the same meaning "
            "is left blank and kept in the VACCINELIST note ('Vaccine detail')", "C3, 12/14", "the detail would be lost"),
    Default("IMM_NOT_GIVEN_NOTE", "immunizations", "Refused / not given vaccines go to the VACCINELIST note",
            "README D6", "they would be excluded"),
    Default("IMM_STATUS_UNKNOWN_NOTE", "immunizations", "Vaccines with given status unknown ('U') go to the VACCINELIST "
            "note as a plain 'Vaccine' line (no status label)", "client decision #26", "they would be excluded or "
            "loaded as given"),
    Default("IMM_NO_CODE_NOTE", "immunizations", "Vaccines without a CVX / CPT code go to the VACCINELIST note",
            "decision 4 / S04 R4", "they would be excluded"),
    Default("IMM_NO_DATE_NOTE", "immunizations", "Vaccines without an administered date go to the VACCINELIST note",
            "decision 4 / spec: Administered Date required", "they would be excluded"),
    Default("VIT_STRUCTURED", "vitals", "Vitals mapped by the S05 query to an athena Vital Name load as structured",
            "decision 4 / S05 R3", "-"),
    Default("VIT_UNIT_NORMALISED", "vitals", "Units rewritten to athena's values (lb -> lbs, deg F -> F, inches -> in ...)",
            "Vitals spec: unit list", "rows with other unit spellings would be rejected by athena"),
    Default("VIT_VALUE_TRAILING_ZERO", "vitals", "Trailing zeros removed from vital values (150.0 -> 150)",
            "Vitals spec: no trailing zeroes", "athena would reject those rows"),
    Default("SOC_NOTE", "social history", "Social history values go to the SOCIALHISTORY note (one per patient)",
            "decision 4 / README D7", "-"),
    Default("SOC_LATEST_ONLY", "social history", "Only the latest value of each social history item goes in the note (newest "
            "date; same date: the later entry); older values of the item are left out (rows_affected = lines left out)",
            "Natalie 12/17 (12/17/26-ONACallUpdates): 'Please only bring over the most recent/latest entry'",
            "every dated value: 61% of lines repeat, and 2,566 notes are cut at 4,000 characters (12/17 build)"),
    Default("FHX_NOTE", "family history", "All family history goes to the FAMILYHISTORY note (there is no family history "
            "import spec)", "decision 4", "-"),
    Default("SRG_SNOMED", "surgical history", "S/P problems with a SNOMED code load as structured surgical history "
            "(Procedure Code Type SNOMED)", "decision 4 / S08 R3", "-"),
    Default("SRG_UNCODED_NOTE", "surgical history", "Surgical history without a SNOMED code goes to the SURGICALHISTORY "
            "note", "decision 4 / README D8", "they would be excluded"),
)
_DEFAULT_IDS = frozenset(d.id for d in DEFAULTS)


# ---------- pure helpers

def _code(column: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", column.upper()).strip("_")


_DATE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")


@lru_cache(maxsize=1 << 16)
def valid_date(value: str) -> bool:
    """MM/DD/YYYY and a real calendar date. Cached: the same dates repeat millions of times in a full run."""
    m = _DATE.fullmatch(value or "")
    if not m:
        return False
    try:
        date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    except ValueError:
        return False
    return True


def _ymd(value: str) -> str:
    return value[6:10] + value[0:2] + value[3:5]


def norm_number(value: str) -> str:
    """A whole number the database driver may have written as '1.0' -> '1'. Anything else is returned stripped."""
    v = (value or "").strip()
    return v.split(".")[0] if re.fullmatch(r"-?\d+\.0+", v) else v


def _cell(value: str) -> str:
    """Structured cells: athena rejects tabs; line breaks become spaces too (one-line cells)."""
    return re.sub(r"[\t\r\n]", " ", (value or "").replace("\r\n", " "))


def _one_line(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


PM_ID_CATEGORY = "Legacy Patient ID"        # the queries' Record Number Category 1: Client Record Number 1 = PM id


def pm_id_of(row: dict[str, str]) -> str:
    return row.get("Client Record Number 1", "").strip() if row.get("Record Number Category 1") == PM_ID_CATEGORY else ""


def read_pm_patients(path: Path) -> dict[str, dict[str, str]]:
    """PM id -> name / DOB / sex from the Stage 1 PM patient file (demographicsmatch.csv: Record Number Category 1 =
    'Legacy Patient ID'). Only those five values are kept in memory. Errors never quote a value."""
    cols = ("Last Name", "First Name", "Middle Name", "DOB", "Legal Sex", "Record Number Category 1", "Client Record Number 1")
    out: dict[str, dict[str, str]] = {}
    for row in read_rows(path, cols):
        pm = pm_id_of(row)
        if not pm:
            continue
        if pm in out:
            raise BuildError("PM_PATIENT_DUPLICATE", f"{path.name}: a PM patient id appears twice")
        out[pm] = {"Last Name": row["Last Name"], "First Name": row["First Name"], "Middle Name": row["Middle Name"],
                   "DOB": row["DOB"], "sex": row["Legal Sex"]}
    if not out:
        raise BuildError("PM_PATIENTS_EMPTY", f"{path.name}: no 'Legacy Patient ID' rows")
    return out


def patient_of(row: dict[str, str]) -> dict[str, str]:
    return {"mrn": norm_number(row.get("src_ehr_mrn", "")), "Last Name": row.get("Last Name", ""),
            "First Name": row.get("First Name", ""), "DOB": row.get("DOB", ""),
            "sex": row.get("Sex") or row.get("Legal Sex") or ""}


def spec_row(target: str, patient: dict[str, str], data: dict[str, str]) -> dict[str, str]:
    """The full output row in spec column order. A data column the spec does not have is a programming error (KeyError)."""
    headers = SPEC_HEADERS[target]
    unknown = set(data) - set(headers)
    if unknown:
        raise KeyError(f"not in the {target} spec: {sorted(unknown)}")
    fixed = {"Record Number Category 1": RECORD_CATEGORY, "Client Record Number 1": patient["mrn"],
             "Last Name": patient["Last Name"], "First Name": patient["First Name"], "DOB": patient["DOB"],
             "Middle Name": patient.get("Middle Name", ""),
             "Sex": patient["sex"], "Legal Sex": patient["sex"]}
    return {h: fixed[h] if h in fixed else data.get(h, "") for h in headers}


def item_date(row: dict[str, str], *columns: str) -> tuple[str, str]:
    """(date, kind) for a note line: the first valid clinical date column, else the database entry date, else undated."""
    for c in columns:
        if valid_date(row.get(c, "")):
            return row[c], ""
    entered = (row.get("src_db_created") or "")[:10]
    return (entered, "entered") if valid_date(entered) else ("", "")


def qualifier_class(qualifier: str) -> str:
    key = re.sub(r"[^A-Z0-9?]", "", (qualifier or "").upper())
    return _QUALIFIERS.get(key, "UNKNOWN")


def verdict(row: dict[str, str]) -> tuple[str, str]:
    """What the query's include_flag / exclude_reason said: Y, ASK, NOTE (N + Notesfield) or EXCLUDE (+ reason code)."""
    flag = (row.get("include_flag") or "Y").strip().upper()
    reason = (row.get("exclude_reason") or "").strip()
    if flag == "Y":
        return "Y", ""
    if flag == "ASK":
        return "ASK", ""
    if flag == "N":
        if "notesfield" in reason.lower():
            return "NOTE", ""
        return "EXCLUDE", _QUERY_REASONS.get(reason.lower(), "QUERY_EXCLUDED")
    return "EXCLUDE", "UNKNOWN_INCLUDE_FLAG"


def validate(target: str, data: dict[str, str]) -> str | None:
    """Cheap spec checks for a structured row; returns an error code or None."""
    for c in _REQUIRED[target]:
        if not data.get(c, "").strip():
            return f"MISSING_{_code(c)}"
    for c, allowed in _ALLOWED[target].items():
        if data.get(c, "") not in allowed:
            return f"INVALID_{_code(c)}"
    for c in _DATES[target]:
        if data.get(c) and not valid_date(data[c]):
            return f"INVALID_{_code(c)}"
    if target == "Problems" and data.get("Status", "") in ("active", "") and data.get("End Date"):
        return "ACTIVE_WITH_END_DATE"
    return None


def norm_vital_value(value: str) -> tuple[str | None, bool]:
    """Numeric vital value (or 'sys/dia') without trailing zeros -> (value, trimmed?); (None, False) when not numeric."""
    parts = (value or "").strip().split("/")
    if len(parts) > 2 or not all(re.fullmatch(r"\d+(\.\d+)?", p) for p in parts):
        return None, False
    clean = [p.rstrip("0").rstrip(".") if "." in p else p for p in parts]
    return "/".join(clean), clean != parts


def norm_unit(vital: str, unit: str) -> str | None:
    key = re.sub(r"deg|°|\.|\s", "", (unit or "").lower())
    return _UNITS[_UNIT_REQUIRED[vital]].get(key)


def compose_note(items: list[NoteItem], fallback_date: str | None) -> tuple[str, str, bool]:
    """One note from a patient's items for one section -> (text, note date, truncated?). Newest first, undated last;
    ties ordered by label and text so the result never depends on input order."""
    ordered = sorted(items, key=lambda i: (i.label, i.text, i.kind))
    ordered = sorted(ordered, key=lambda i: _ymd(i.date) if i.date else "", reverse=True)
    lines = []
    for i in ordered:
        prefix = (i.date + (" (entered)" if i.kind == "entered" else "")) if i.date else "date unknown"
        lines.append(f"{prefix} {i.label}: {_one_line(i.text)}")
    note_date = ordered[0].date if ordered[0].date else fallback_date
    if not note_date:
        raise BuildError("NO_NOTE_DATE", "a note has no dated item and no extraction date - pass --extraction-date")
    text = "\n".join(lines)
    if len(text) <= NOTE_MAX:
        return text, note_date, False
    used, keep = 0, 0
    for n, line in enumerate(lines):
        marker = f"[list shortened: {len(lines) - n - 1} more items in the legacy record]"
        if used + len(line) + 1 + len(marker) > NOTE_MAX:
            break
        used, keep = used + len(line) + 1, n + 1
    marker = f"[list shortened: {len(lines) - max(keep, 1)} more items in the legacy record]"
    if keep == 0:
        room = NOTE_MAX - len(marker) - 1 - 3
        return lines[0][:room] + "...\n" + marker, note_date, True
    return "\n".join(lines[:keep]) + "\n" + marker, note_date, True


# ---------- per-query rules (Strategy registry: one pure classifier per extract query)

def _note(section: str, row_date: tuple[str, str], label: str, text: str, *defaults: str, reason: str = "") -> Outcome:
    return Outcome(NOTE, note=NoteItem(section, row_date[0], row_date[1], label, text), reason=reason, defaults=defaults)


def _excluded(reason: str, *defaults: str) -> Outcome:
    return Outcome(EXCLUDED, reason=reason, defaults=defaults)


def _structured(target: str, data: dict[str, str], fallback: Outcome | None, *defaults: str) -> Outcome:
    return Outcome(STRUCTURED, target=target, data={k: _cell(v) for k, v in data.items()}, note=fallback and fallback.note,
                   defaults=defaults)


def _status_suffix(status: str) -> str:
    return f" ({status})" if status and status != "active" else ""


def classify_scope(r: dict[str, str]) -> Outcome:
    if norm_number(r.get("src_nkda", "")).upper() in ("Y", "YES", "1", "T", "TRUE"):
        return _note("ALLERGY", ("", ""), "Allergy", "No known drug allergies (legacy chart flag)", "ALG_NKDA_NOTE")
    return _excluded("SCOPE_ROW_NO_CLINICAL_DATA")


def classify_problem(r: dict[str, str]) -> Outcome:
    q = qualifier_class(r.get("src_qualifier", ""))
    if q in ("FH", "SP"):
        return _excluded("DUPLICATE_OF_S07" if q == "FH" else "DUPLICATE_OF_S08")
    v, why = verdict(r)
    if v == "EXCLUDE":
        return _excluded(why)
    status = r["Status"].strip().lower()
    code_type, code = r["Problem Code Type"].strip(), r["Problem Code"].strip()
    if q == "RULE_OUT" or (v == "ASK" and r.get("src_stop_reason", "").strip().upper() == "O"):
        return _excluded("PROBLEM_RULED_OUT", "PRB_RULED_OUT_EXCLUDED")
    if v == "ASK":
        return _excluded("PROBLEM_REMOVED", "PRB_REMOVED_EXCLUDED")
    suffix = _status_suffix(status)
    text = (r["Problem Note"].strip() or "(no description)") + (f" [{code_type} {code}]" if code else "")
    when = item_date(r, "Start Date")
    as_note = _note("PROBLEMLIST", when, "Problem" + suffix, text)
    if q == "HISTORY":
        return _note("PASTMEDICALHISTORY", when, "Past history" + suffix, text, "PRB_HISTORY_NOTE")
    if q == "UNKNOWN":
        return _note("PROBLEMLIST", when, "Problem" + suffix, text, "PRB_QUALIFIER_UNKNOWN_NOTE")
    if not code or v == "NOTE":
        return _note("PROBLEMLIST", when, "Problem" + suffix, text, "PRB_UNCODED_NOTE")
    data = {c: r[c] for c in ("ICD-10 Codes", "Start Date", "Problem Note", "End Date", "Extraction Date")}
    data.update({"Problem Code Type": code_type, "Problem Code": code, "Status": status})
    defaults = ["PRB_CODE_SNOMED" if code_type == "SNOMED" else "PRB_CODE_ICD10"]
    if status not in ("active", ""):
        defaults.append("PRB_INACTIVE_STRUCTURED")
        changed = r["src_db_updated"].strip()[:10]
        if not data["End Date"].strip() and valid_date(changed):
            data["End Date"] = changed
            defaults.append("PRB_END_DATE_LAST_CHANGED")
    defaults += ["PRB_HISTORY_OF_STRUCTURED"] if q == "HISTORY_OF" else []
    return _structured("Problems", data, as_note, *defaults)


def classify_medication(r: dict[str, str]) -> Outcome:
    v, why = verdict(r)
    if v == "EXCLUDE":
        return _excluded(why)
    status = norm_number(r["Status"])
    supply = r.get("src_med_category", "").strip().upper() == "N"
    text = r["Medication Name"].strip() or "(no name)"
    for label, col in (("Sig", "Sig"), ("Note", "Note"), ("stopped", "Stop Date")):
        text += f" - {label}: {r[col].strip()}" if r[col].strip() else ""
    label = "Medication" + (" (supply / equipment)" if supply else "") + (" (inactive)" if status == "0" else "")
    when = item_date(r, "Start Date")
    if supply:
        return _note("MEDICATIONLIST", when, label, text, "MED_SUPPLY_NOTE")
    if not (r["Medication ID"].strip() and r["Concept Type"].strip()) or v == "NOTE":
        return _note("MEDICATIONLIST", when, label, text, "MED_UNCODED_NOTE")
    data = {c: r[c] for c in ("Medication Name", "Medication ID", "Concept Type", "Sig", "Fill Date", "Start Date",
                              "Stop Date", "Stop Reason", "Note", "Extraction Date")}
    data["Status"] = status
    ctype = r["Concept Type"].strip()
    defaults = ["MED_RXNORM"] if ctype == "RxNorm_ID" else ["MED_NDC"] if ctype == "NDC" else []
    if status == "0":
        defaults.append("MED_INACTIVE")
        if r.get("src_stop_reason", "").strip() and not r["Stop Reason"].strip():
            defaults.append("MED_STOP_REASON_BLANK")
    return _structured("Medication", data, _note("MEDICATIONLIST", when, label, text), *defaults)


def classify_allergy(r: dict[str, str]) -> Outcome:
    v, why = verdict(r)
    if v == "EXCLUDE":
        return _excluded(why)
    status = norm_number(r["Allergy Status"])
    flags, notes = r.get("src_reaction_flags", "").strip(), r["Notes"].strip()
    text = (r["Allergy Name"].strip() or "(no name)") + (f" - reactions: {flags}" if flags else "")
    text += (f" - {notes}" if notes else "") + (f" - stopped {r['src_stop_date']}" if r.get("src_stop_date") else "")
    when = item_date(r, "Onset Date")
    if v == "ASK":
        return _excluded("ALLERGY_REMOVED", "ALG_REMOVED_EXCLUDED")
    label = "Allergy" + (" (inactive)" if status == "0" else "")
    if not (r["Allergy Code"].strip() and r["Allergy Concept Type"].strip()) or v == "NOTE":
        return _note("ALLERGY", when, label, text, "ALG_UNCODED_NOTE")
    data = {c: r[c] for c in ("Allergy Code", "Allergy Concept Type", "Allergy Name", "Onset Date", "Extraction Date",
                              "Allergy Reaction 1", "Allergy Reaction Severity 1")}
    data["Allergy Status"] = status
    data["Notes"] = (f"{notes} | " if notes and flags else notes if not flags else "") + \
        (f"Reactions (legacy): {flags}" if flags else "")
    data["Notes"] = data["Notes"][:NOTE_MAX]
    defaults = ["ALG_CODED"] + (["ALG_REACTION_FLAGS_IN_NOTES"] if flags else []) + \
        (["ALG_INACTIVE_STRUCTURED"] if status == "0" else [])
    return _structured("Allergies", data, _note("ALLERGY", when, label, text), *defaults)


def _vaccine_values(r: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """(columns to change to athena's values, details athena has no value for). Amount and Units only count together."""
    amount, unit = r["Amount"].strip(), vaccine_crosswalk.units(r["Units"])
    want = {"Route": vaccine_crosswalk.route(r["Route"]), "Vaccine Site": vaccine_crosswalk.site(r["Vaccine Site"]),
            "Units": unit}
    unmapped = [f"{label}: {_one_line(r[c])}" for label, c in (("route", "Route"), ("site", "Vaccine Site")) if want[c] is None]
    if amount and not unit:
        want["Amount"] = ""
        unmapped.append(f"amount: {_one_line(amount + ' ' + r['Units'])}")
    return {c: v or "" for c, v in want.items() if (v or "") != r[c]}, unmapped


def classify_immunization(r: dict[str, str]) -> Outcome:
    given = r.get("src_was_given", "").strip().upper()
    code, ctype = r["Genus ID"].strip(), r["Concept Type"].strip()
    text = (r["Genus Name"].strip() or "(no name)") + (f" [{ctype} {code}]" if code else "")
    historical = r.get("src_historical", "").strip().upper() == "Y"
    text += " - patient-reported" if historical else ""
    when = item_date(r, "Administered Date")
    if given == "N":
        return _note("VACCINELIST", when, "Vaccine (not given / declined)", text, "IMM_NOT_GIVEN_NOTE")
    if given != "Y":
        return _note("VACCINELIST", when, "Vaccine", text, "IMM_STATUS_UNKNOWN_NOTE")
    if not (code and ctype):
        return _note("VACCINELIST", when, "Vaccine (no vaccine code)", text, "IMM_NO_CODE_NOTE")
    if not valid_date(r["Administered Date"]):
        return _note("VACCINELIST", when, "Vaccine (no administered date)", text, "IMM_NO_DATE_NOTE")
    v, why = verdict(r)
    if v == "EXCLUDE":
        return _excluded(why)
    if v == "NOTE":
        return _note("VACCINELIST", when, "Vaccine", text, "IMM_NO_CODE_NOTE")
    data = {c: r[c] for c in ("Genus ID", "Genus Name", "Concept Type", "Administered Date", "Vaccinator", "Route",
                              "Vaccine Site", "Lot Number", "Manufacturer of the Vaccine", "Expiration Date",
                              "Extraction Date", "Amount", "Units", "Date on VIS", "VIS Given")}
    defaults = ["IMM_STRUCTURED"] + (["IMM_PATIENT_REPORTED"] if historical else [])
    if historical and data["Vaccinator"].strip():
        data["Vaccinator"] = ""
        defaults.append("IMM_VACCINATOR_BLANK")
    changes, unmapped = _vaccine_values(r)
    data.update(changes)
    defaults += (["IMM_CROSSWALK"] if changes else []) + (["IMM_UNMAPPED_TO_NOTE"] if unmapped else [])
    if unmapped:
        note = _note("VACCINELIST", when, "Vaccine detail", f"{text} - {', '.join(unmapped)}")
        return replace(_structured("Immunization", data, note, *defaults), also_note=True)
    return _structured("Immunization", data, _note("VACCINELIST", when, "Vaccine", text), *defaults)


def classify_vital(r: dict[str, str]) -> Outcome:
    name = r["Vital Name"].strip()
    if name not in VITAL_NAMES:
        return _excluded("VITAL_NOT_MAPPABLE")
    v, why = verdict(r)
    if v == "EXCLUDE":
        return _excluded(why)
    value, trimmed = norm_vital_value(r["Value"])
    if value is None:
        return _excluded("VITAL_VALUE_NOT_NUMERIC")
    if name == "Blood Pressure" and len(value) > 10:
        return _excluded("VITAL_VALUE_INVALID")
    units, defaults = r["Units"].strip(), ["VIT_STRUCTURED"]
    if name in _UNIT_REQUIRED:
        fixed = norm_unit(name, units)
        if fixed is None:
            return _excluded("VITAL_UNIT_INVALID")
        defaults += ["VIT_UNIT_NORMALISED"] if fixed != units else []
        units = fixed
    defaults += ["VIT_VALUE_TRAILING_ZERO"] if trimmed else []
    data = {"Vital Name": name, "Value": value, "Units": units, "Date Recorded": r["Date Recorded"].strip(),
            "Time Recorded": r["Time Recorded"]}
    return _structured("Vitals", data, None, *defaults)


def classify_social(r: dict[str, str]) -> Outcome:
    if r["src_obs_name"].strip().upper() not in SOCIAL_BASICS:
        return _excluded("SOCIAL_NOT_BASIC", "SOC_BASICS_ONLY")
    when, kind = item_date(r, "Note Date")
    item = NoteItem("SOCIALHISTORY", when, kind, "Social history", r["Notes"].strip() or "(no text)",
                    r["src_obs_name"].strip().upper())
    return Outcome(NOTE, note=item, defaults=("SOC_NOTE",))


def classify_family(r: dict[str, str]) -> Outcome:
    return _note("FAMILYHISTORY", item_date(r, "Note Date"), "Family history", r["Notes"].strip() or "(no text)", "FHX_NOTE")


def classify_surgery(r: dict[str, str]) -> Outcome:
    source = r["src_source"].strip().upper()
    if source.startswith("OBS ") and source[4:].strip() not in SURGICAL_BASICS:
        return _excluded("SURGICAL_NOT_BASIC", "SRG_BASICS_ONLY")
    v, why = verdict(r)
    if v == "EXCLUDE":
        return _excluded(why)
    ctype, proc = r["Procedure Code Type"].strip(), r["Procedure"].strip()
    text = (r["Note"].strip() or proc or "(no description)") + (f" [{ctype} {proc}]" if ctype and proc else "")
    when = item_date(r, "Surgery Date")
    if ctype != "SNOMED" or not proc or v == "NOTE":
        return _note("SURGICALHISTORY", when, "Surgery", text, "SRG_UNCODED_NOTE")
    data = {c: r[c] for c in ("Procedure Code Type", "Procedure", "Surgery Date", "Note")}
    return _structured("Surgicalhistory", data, _note("SURGICALHISTORY", when, "Surgery", text), "SRG_SNOMED")


@dataclass(frozen=True)
class QueryRule:
    key: str
    required: tuple[str, ...]
    classify: Callable[[dict[str, str]], Outcome]


def _cols(sex: str, *more: str) -> tuple[str, ...]:
    return ("src_ehr_mrn", "Last Name", "First Name", "DOB", sex, *more)


_FLAGS = ("include_flag", "exclude_reason")
QUERIES = {q.key: q for q in (
    QueryRule("EHR_S00_patient_scope", _cols("Legal Sex", "src_nkda"), classify_scope),
    QueryRule("EHR_S01_problems", _cols("Sex", "Problem Code Type", "Problem Code", "ICD-10 Codes", "Start Date", "Status",
                                        "Problem Note", "End Date", "Extraction Date", "src_qualifier", "src_stop_reason",
                                        "src_db_created", "src_db_updated", "src_entered_location",
                                        "src_signed_by", *_FLAGS), classify_problem),
    QueryRule("EHR_S02_medications", _cols("Legal Sex", "Medication Name", "Medication ID", "Concept Type", "Sig", "Fill Date",
                                           "Start Date", "Stop Date", "Stop Reason", "Status", "Note", "Extraction Date",
                                           "src_stop_reason", "src_med_category", "src_db_created", "src_entered_location",
                                           "src_signed_by", *_FLAGS),
              classify_medication),
    QueryRule("EHR_S03_allergies", _cols("Legal Sex", "Allergy Code", "Allergy Concept Type", "Allergy Name", "Onset Date",
                                         "Allergy Status", "Notes", "Extraction Date", "Allergy Reaction 1",
                                         "Allergy Reaction Severity 1", "src_reaction_flags", "src_stop_date",
                                         "src_db_created", *_FLAGS), classify_allergy),
    QueryRule("EHR_S04_immunizations", _cols("Legal Sex", "Genus ID", "Genus Name", "Concept Type", "Administered Date",
                                             "Vaccinator", "Route", "Vaccine Site", "Lot Number",
                                             "Manufacturer of the Vaccine", "Expiration Date", "Extraction Date", "Amount",
                                             "Units", "Date on VIS", "VIS Given", "src_historical", "src_was_given",
                                             "src_db_created", *_FLAGS), classify_immunization),
    QueryRule("EHR_S05_vitals_A", _cols("Legal Sex", "Vital Name", "Value", "Units", "Date Recorded", "Time Recorded",
                                        *_FLAGS), classify_vital),
    QueryRule("EHR_S06_social_history_A", _cols("Legal Sex", "Notes", "Note Date", "src_obs_name"), classify_social),
    QueryRule("EHR_S07_family_history", _cols("Legal Sex", "Notes", "Note Date"), classify_family),
    QueryRule("EHR_S08_surgical_history", _cols("Sex", "Procedure Code Type", "Procedure", "Surgery Date", "Note", "src_source", *_FLAGS),
              classify_surgery),
)}
LOOKUP_KEYS = frozenset({"EHR_S05_vitals_B", "EHR_S06_social_history_B"})   # Query B = lookup lists, no patients


def classify(key: str, row: dict[str, str]) -> Outcome:
    """One input row -> structured / note / excluded. Structured rows that fail the spec check fall back to their note."""
    if not patient_of(row)["mrn"]:
        return _excluded("NO_EHR_ID", "ALL_NO_EHR_ID")
    out = QUERIES[key].classify(row)
    if out.kind != STRUCTURED:
        return out
    error = validate(out.target, out.data)
    if error is None:
        return out
    if out.note is not None:
        return Outcome(NOTE, note=out.note, reason=error, defaults=("VALIDATION_TO_NOTE",))
    return _excluded(error, "VALIDATION_EXCLUDED")


def apply_ona_scope(key: str, row: dict[str, str], out: Outcome, ona: OnaScope) -> Outcome:
    """C1 / C2: problems stay when ONA entered or billed them; medications when ONA entered them or they are active."""
    if out.kind == EXCLUDED or key not in ("EHR_S01_problems", "EHR_S02_medications"):
        return out
    problems = key == "EHR_S01_problems"
    if ona.entered(row):
        rule = "PRB_ONA_ENTERED" if problems else "MED_ONA_ENTERED"
    elif problems:
        if not ona.billed(pm_id_of(row), row["ICD-10 Codes"]):
            return _excluded("PROBLEM_OTHER_PRACTICE", "PRB_OTHER_PRACTICE_EXCLUDED")
        rule = "PRB_ONA_BILLED"
    elif norm_number(row["Status"]) != "1":
        return _excluded("MEDICATION_OTHER_PRACTICE_INACTIVE", "MED_OTHER_PRACTICE_EXCLUDED")
    else:
        rule = "MED_OTHER_PRACTICE_ACTIVE"
    return replace(out, defaults=(*out.defaults, rule))


# ---------- input discovery and reading

_FILE = re.compile(r"(EHR_S\d{2}_\w+?)\.csv(\.gz)?", re.IGNORECASE)


def _has_inputs(folder: Path) -> bool:
    return any(_FILE.fullmatch(p.name) for p in folder.iterdir() if p.is_file())


def batch_folders(folders: list[Path]) -> list[Path]:
    """Each folder is a batch; a folder without extract files whose sub-folders have them stands for those (sorted)."""
    out = []
    for f in folders:
        if not f.is_dir():
            raise BuildError("INPUT_FOLDER_MISSING", f"not a folder: {f}")
        subs = [] if _has_inputs(f) else sorted(s for s in f.iterdir() if s.is_dir() and _has_inputs(s))
        out += subs or [f]
    return out


def discover(batches: list[Path]) -> tuple[dict[str, list[tuple[int, Path]]], int]:
    """Query key -> [(batch number, file)] in batch order, and the number of lookup files ignored."""
    found: dict[str, list[tuple[int, Path]]] = {}
    unknown, ignored = set(), 0
    for n, folder in enumerate(batches):
        here = set()
        for p in sorted(folder.iterdir()):
            m = _FILE.fullmatch(p.name) if p.is_file() else None
            if not m:
                continue
            key = m.group(1)
            if key in LOOKUP_KEYS:
                ignored += 1
            elif key not in QUERIES:
                unknown.add(key)
            elif key in here:
                raise BuildError("DUPLICATE_INPUT_FILE", f"{key} is in {folder} more than once (.csv and .csv.gz)")
            else:
                here.add(key)
                found.setdefault(key, []).append((n, p))
    if unknown:
        raise BuildError("UNKNOWN_INPUT_KEY", f"not an expected extract query: {', '.join(sorted(unknown))}")
    if not found:
        raise BuildError("NO_INPUT_FILES", "no EHR_S00..S08 extract files in the input folders")
    return found, ignored


def read_rows(path: Path, required: tuple[str, ...]) -> Iterator[dict[str, str]]:
    """Rows of one extract CSV (UTF-8, header row, as clinical_extract writes them), streamed."""
    opener = gzip.open if path.name.lower().endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None) or []
        missing = [c for c in required if c not in header]
        if missing:
            raise BuildError("MISSING_COLUMNS", f"{path.name} lacks {', '.join(missing)}")
        width = len(header)
        for values in reader:
            if len(values) < width:
                values += [""] * (width - len(values))
            yield dict(zip(header, values, strict=False))


# ---------- notes spool (bounded memory: note items wait on disk until every input is read)

class NoteSpool:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
                              "CREATE TABLE patients (mrn TEXT PRIMARY KEY, last TEXT, first TEXT, dob TEXT, sex TEXT, middle TEXT);"
                              "CREATE TABLE items (mrn TEXT, section TEXT, date TEXT, kind TEXT, label TEXT, text TEXT, query TEXT, source TEXT, "
                              "item TEXT);")
        self.pending: list[tuple] = []
        self.known: set[str] = set()

    def add(self, patient: dict[str, str], item: NoteItem, query: str = "", source: str = "") -> None:
        if patient["mrn"] not in self.known:          # the first row seen gives the note's name / DOB / sex
            self.known.add(patient["mrn"])
            self.db.execute("INSERT INTO patients VALUES (?, ?, ?, ?, ?, ?)",
                            (patient["mrn"], patient["Last Name"], patient["First Name"], patient["DOB"], patient["sex"],
                             patient.get("Middle Name", "")))
        self.pending.append((patient["mrn"], item.section, item.date, item.kind, item.label, item.text, query, source, item.item))
        if len(self.pending) >= 10_000:
            self.flush()

    def flush(self) -> None:
        self.db.executemany("INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", self.pending)
        self.pending = []

    def groups(self) -> Iterator[tuple[dict[str, str], str, list[NoteItem], list[tuple[str, str]]]]:
        """(patient, section, items, (query, source id) per item) one patient-section at a time, by MRN then section."""
        self.flush()
        cur = self.db.execute("SELECT i.mrn, i.section, i.date, i.kind, i.label, i.text, p.last, p.first, p.dob, p.sex, p.middle, "
                              "i.query, i.source, i.item FROM items i JOIN patients p ON p.mrn = i.mrn "
                              "ORDER BY i.mrn, i.section, i.rowid")
        for (mrn, section), rows in itertools.groupby(cur, key=lambda r: (r[0], r[1])):
            rows = list(rows)
            last, first, dob, sex, middle = rows[0][6:11]
            patient = {"mrn": mrn, "Last Name": last, "First Name": first, "DOB": dob, "sex": sex, "Middle Name": middle}
            yield (patient, section, [NoteItem(section, r[2], r[3], r[4], r[5], r[13]) for r in rows],
                   [(r[11], r[12]) for r in rows])

    def close(self) -> None:
        self.db.close()


# ---------- T0 cutoff and baseline keys (identity + fingerprint per output item, for the T1 catch-up diff)

SOURCE_ID = {"EHR_S00_patient_scope": ("src_ehr_pid",), "EHR_S01_problems": ("src_problem_id",),
             "EHR_S02_medications": ("src_medication_id",), "EHR_S03_allergies": ("src_allergy_id",),
             "EHR_S04_immunizations": ("src_immunization_id",), "EHR_S05_vitals_A": ("src_obs_id",),
             "EHR_S06_social_history_A": ("src_obs_id",), "EHR_S07_family_history": ("src_table", "src_id"),
             "EHR_S08_surgical_history": ("src_source", "src_problem_id")}
BASELINE_HEADERS = ("file", "row", "query", "source_id", "ehr_mrn", "fingerprint")


def source_id(key: str, row: dict[str, str]) -> str:
    return ":".join(row.get(c, "").strip() for c in SOURCE_ID[key])


def _without_pull_date(data: dict[str, str]) -> dict[str, str]:
    """The item without 'Extraction Date': it is the day of the pull, so it would make every item look changed at T1."""
    return {k: v for k, v in data.items() if k != "Extraction Date"}


def fingerprint(*parts: object) -> str:
    """sha256 of what athena receives for the item (never the patient's name / DOB, never source-only columns)."""
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


# Rows with no created date are held by their own clinical date instead (a history entry dated after the cutoff was entered
# after it): the column per query. Keys not listed keep the old rule (no created date = T0).
DATED_BY = {"EHR_S05_vitals_A": "Date Recorded", "EHR_S06_social_history_A": "Note Date", "EHR_S07_family_history": "Note Date",
            "EHR_S08_surgical_history": "Surgery Date"}


def dated_ymd(key: str, row: dict[str, str]) -> str | None:
    """The row's clinical date (DATED_BY column) as YYYYMMDD, or None when the query has none or the value is not a date."""
    day = row.get(DATED_BY.get(key, ""), "").strip()[:10]
    return _ymd(day) if valid_date(day) else None


def created_ymd(row: dict[str, str]) -> str | None:
    """src_db_created ('MM/DD/YYYY HH24:MI') as YYYYMMDD, or None when the row has no usable created date."""
    day = row.get("src_db_created", "").strip()[:10]
    return _ymd(day) if valid_date(day) else None


# ---------- build

class Tally:
    """Counts only (no patient data): reconciliation per input / output, and rows affected per default rule."""
    def __init__(self):
        self.c: Counter = Counter()
        self.defaults: Counter = Counter()
        self.inputs: list[str] = []

    def row(self, key: str, out: Outcome) -> None:
        self.c[("input", key, "rows_in", "")] += 1
        self.c[("input", key, out.kind if out.kind != NOTE else "to_notes", "")] += 1
        if out.kind == EXCLUDED:
            self.c[("input", key, "excluded_by_reason", out.reason)] += 1
        elif out.kind == NOTE:
            self.c[("input", key, "to_notes_by_section", out.note.section)] += 1
            if out.reason:
                self.c[("input", key, "to_notes_failed_validation", out.reason)] += 1
        self.defaults["ALL_FULL_HISTORY"] += 1
        self.defaults.update(out.defaults)

    def rows(self) -> list[tuple[str, str, str, str, int]]:
        out = []
        for key in self.inputs:
            out += [("input", key, m, "", self.c[("input", key, m, "")]) for m in ("rows_in", STRUCTURED, "to_notes",
                                                                                   EXCLUDED)]
            out += sorted((s, n, m, r, v) for (s, n, m, r), v in self.c.items() if s == "input" and n == key and r)
        out += sorted((s, n, m, r, v) for (s, n, m, r), v in self.c.items() if s == "output")
        return out


def file_of(target: str, data: dict[str, str]) -> str:
    """Output file stem for a structured row: medications split by Status (0 historical, else active)."""
    if target != "Medication":
        return target
    return "Medication_1_historical" if data.get("Status") == "0" else "Medication_2_active"


def _write_csv(path: Path, header: tuple[str, ...] | list[str], rows) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def build(folders: list[Path], out: Path, extraction_date: str | None = None,
          pm_patients: dict[str, dict[str, str]] | None = None, created_cutoff: str | None = None,
          ona: OnaScope | None = None) -> dict[str, int]:
    """Read every extract CSV, write the athena files + reports into `out`. Files are made in out/_building and moved in
    only when the whole build succeeded; on any BuildError nothing new is left in `out`. Returns summary counts.
    pm_patients (read_pm_patients): name / DOB / sex from PM and patients outside the PM load excluded - the CLI always
    passes it; None (unit tests of the clinical rules only) keeps the values the queries emit.
    created_cutoff (MM/DD/YYYY): rows created in athenaFlow after that day are held for T1 (CREATED_AFTER_CUTOFF).
    ona (read_billed + read_users): keeps ONA's problems and medications (C1 / C2) - the CLI always passes it.
    baseline_keys.csv: one line per output row / note item - identity (query + source id + EHR MRN) and fingerprint."""
    if extraction_date is not None and not valid_date(extraction_date):
        raise BuildError("BAD_EXTRACTION_DATE", "--extraction-date must be MM/DD/YYYY")
    if created_cutoff is not None and not valid_date(created_cutoff):
        raise BuildError("BAD_CREATED_CUTOFF", "--created-cutoff must be MM/DD/YYYY")
    inputs, ignored = discover(batch_folders(folders))
    stage = out / STAGING
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    tally = Tally()
    try:
        _run(inputs, stage, tally, extraction_date, pm_patients, _ymd(created_cutoff) if created_cutoff else None, ona)
        _write_reports(stage, tally)
        for p in sorted(stage.iterdir()):
            os.replace(p, out / p.name)
        stage.rmdir()
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    summary = {f"{t}.csv": tally.c[("output", f"{t}.csv", "rows_written", "")] for t in OUTPUT_FILES}
    summary.update(notes=tally.c[("output", "Notesfield.csv", "notes_written", "")],
                   notes_truncated=tally.defaults["NOTE_TRUNCATED"],
                   rows_in=sum(v for (s, _, m, r), v in tally.c.items() if s == "input" and m == "rows_in" and not r),
                   excluded=sum(v for (s, _, m, r), v in tally.c.items() if s == "input" and m == EXCLUDED and not r),
                   notes_dated_by_fallback=tally.defaults["NOTE_DATE_FALLBACK"], lookup_files_ignored=ignored)
    return summary


def _run(inputs: dict[str, list[tuple[int, Path]]], stage: Path, tally: Tally, extraction_date: str | None,
         pm_patients: dict[str, dict[str, str]] | None, cutoff: str | None = None, ona: OnaScope | None = None) -> None:
    batch_of: dict[str, int] = {}
    in_two: set[str] = set()
    latest = ""
    spool = NoteSpool(stage / "notes.sqlite")
    try:
        with ExitStack() as stack:
            writers, written = {}, Counter()
            keys = csv.writer(stack.enter_context(open(stage / "baseline_keys.csv", "w", encoding="utf-8", newline="")))
            keys.writerow(BASELINE_HEADERS)
            for stem, target in OUTPUT_FILES.items():
                fh = stack.enter_context(open(stage / f"{stem}.csv", "w", encoding="utf-8", newline=""))
                writers[stem] = csv.writer(fh)
                writers[stem].writerow(SPEC_HEADERS[target])
            for key in sorted(inputs):
                rule = QUERIES[key]
                tally.inputs.append(key)
                for batch, path in inputs[key]:
                    for row in read_rows(path, rule.required):
                        patient = patient_of(row)
                        if patient["mrn"] and batch_of.setdefault(patient["mrn"], batch) != batch:
                            in_two.add(patient["mrn"])
                        stamp = row.get("Extraction Date", "")
                        if valid_date(stamp) and _ymd(stamp) > _ymd(latest or "00/00/0000"):
                            latest = stamp
                        out = classify(key, row)
                        if pm_patients is not None and out.kind != EXCLUDED:
                            pm = pm_patients.get(pm_id_of(row))
                            if pm is None:
                                out = _excluded("NOT_IN_PM_LOAD", "ALL_NOT_IN_PM_LOAD")
                            else:
                                patient = {**patient, **pm}
                                tally.defaults["ALL_PM_DEMOGRAPHICS"] += 1
                        if cutoff is not None and out.kind != EXCLUDED:
                            made = created_ymd(row)
                            dated = dated_ymd(key, row) if made is None else None
                            if made is not None and made > cutoff:
                                out = _excluded("CREATED_AFTER_CUTOFF", "T0_CREATED_CUTOFF")
                            elif dated is not None and dated > cutoff:
                                out = _excluded("DATED_AFTER_CUTOFF", "T0_DATED_AFTER_CUTOFF")
                            elif made is None:
                                tally.defaults["T0_NO_CREATED_DATE"] += 1
                        if ona is not None:
                            out = apply_ona_scope(key, row, out, ona)
                        tally.row(key, out)
                        if out.kind == STRUCTURED:
                            stem = file_of(out.target, out.data)
                            writers[stem].writerow(spec_row(out.target, patient, out.data).values())
                            written[stem] += 1
                            keys.writerow((f"{stem}.csv", written[stem], key, source_id(key, row),
                                           patient["mrn"], fingerprint(out.target, _without_pull_date(out.data))))
                            tally.c[("output", f"{stem}.csv", "rows_written", "")] += 1
                            tally.defaults["ALL_MATCH_KEY"] += 1
                        if out.kind == NOTE or out.also_note:
                            spool.add(patient, out.note, key, source_id(key, row))
                            tally.defaults["NOTE_ONE_PER_SECTION"] += 1
                            tally.defaults["NOTE_DATE_ENTERED"] += out.note.kind == "entered" and bool(out.note.date)
                            tally.defaults["NOTE_DATE_UNKNOWN"] += not out.note.date
            if in_two:
                raise BuildError("PATIENT_IN_TWO_BATCHES", f"{len(in_two)} patient(s) appear in more than one batch "
                                                           "folder - re-extract or remove the overlapping batch")
            _write_notes(stage / "Notesfield.csv", spool, tally, extraction_date or latest or None, keys)
    finally:
        spool.close()
        (stage / "notes.sqlite").unlink(missing_ok=True)


LATEST_ONLY_SECTIONS = frozenset({"SOCIALHISTORY"})     # Natalie 12/17: only the latest value of each item


def latest_per_item(section: str, items: list[NoteItem], sources: list[tuple[str, str]]
                    ) -> tuple[list[NoteItem], list[tuple[str, str]], int]:
    """For a LATEST_ONLY_SECTIONS note: the newest line of each item (dated beats undated; same date: the later entry, by
    the numeric source id), with its source; plus how many lines were left out. Other sections come back unchanged."""
    if section not in LATEST_ONLY_SECTIONS:
        return items, sources, 0

    def rank(pair: tuple[NoteItem, tuple[str, str]]) -> tuple[str, int, str]:
        item, (_, src) = pair
        return (_ymd(item.date) if item.date else "", int(src) if src.isdigit() else -1, src)

    best: dict[str, tuple[NoteItem, tuple[str, str]]] = {}
    for pair in zip(items, sources, strict=True):
        key = pair[0].item or f"{pair[0].label}|{pair[0].text.split(':', 1)[0]}"
        if key not in best or rank(pair) > rank(best[key]):
            best[key] = pair
    kept = [best[k] for k in sorted(best)]
    return [i for i, _ in kept], [s for _, s in kept], len(items) - len(kept)


def _write_notes(path: Path, spool: NoteSpool, tally: Tally, fallback: str | None, keys) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(NOTESFIELD_HEADERS)
        for n, (patient, section, items, sources) in enumerate(spool.groups(), 1):
            items, sources, dropped = latest_per_item(section, items, sources)
            if dropped:
                tally.c[("output", "Notesfield.csv", "items_not_latest_dropped", section)] += dropped
                tally.defaults["SOC_LATEST_ONLY"] += dropped
            for item, (query, source) in zip(items, sources, strict=True):
                keys.writerow(("Notesfield.csv", n, query, source, patient["mrn"],
                               fingerprint(section, item.date, item.kind, item.label, item.text)))
            text, note_date, cut = compose_note(items, fallback)
            w.writerow(spec_row("Notesfield", patient, {"Section Name": section, "Notes": text,
                                                        "Note Date": note_date}).values())
            tally.c[("output", "Notesfield.csv", "notes_written", "")] += 1
            tally.c[("output", "Notesfield.csv", "notes_written_by_section", section)] += 1
            tally.c[("output", "Notesfield.csv", "items_in_notes", section)] += len(items)
            tally.defaults["ALL_MATCH_KEY"] += 1
            if cut:
                tally.c[("output", "Notesfield.csv", "notes_truncated", section)] += 1
                tally.defaults["NOTE_TRUNCATED"] += 1
            if not any(i.date for i in items):
                tally.defaults["NOTE_DATE_FALLBACK"] += 1


def _write_reports(stage: Path, tally: Tally) -> None:
    for t in (*OUTPUT_FILES, "Notesfield"):
        tally.c.setdefault(("output", f"{t}.csv", "rows_written" if t != "Notesfield" else "notes_written", ""), 0)
    unknown = set(tally.defaults) - _DEFAULT_IDS
    if unknown:
        raise BuildError("UNKNOWN_DEFAULT", f"default rule ids without a description: {', '.join(sorted(unknown))}")
    _write_csv(stage / "reconciliation.csv", ["scope", "name", "metric", "reason", "count"], tally.rows())
    _write_csv(stage / "defaults.csv", ["id", "data_type", "rule", "reason", "rows_affected", "if_ona_decides_otherwise"],
               [(d.id, d.data_type, d.rule, d.reason, tally.defaults[d.id], d.otherwise) for d in DEFAULTS])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="extract CSVs -> athena import files + reconciliation.csv + defaults.csv")
    b.add_argument("--in", dest="inputs", required=True, help="batch folder(s), comma separated")
    b.add_argument("--out", required=True, type=Path)
    b.add_argument("--pm-patients", required=True, type=Path,
                   help="Stage 1 PM patient file (demographicsmatch.csv): name / DOB / sex come from PM")
    b.add_argument("--billed-dx", required=True, type=Path,
                   help="Stage 1 encounter_history.csv: the diagnoses ONA billed in PM (which problems are ONA's)")
    b.add_argument("--ona-users", required=True, type=Path,
                   help="local CSV, column signed_by: ONA staff as the extract writes them (never in the repo)")
    b.add_argument("--created-cutoff", default=None,
                   help="MM/DD/YYYY: rows created in athenaFlow after this day are held for the T1 catch-up (T0 build)")
    b.add_argument("--extraction-date", default=None,
                   help="MM/DD/YYYY Note Date for notes with no dated item (default: latest Extraction Date in the input)")
    a = ap.parse_args(argv)
    try:
        summary = build([Path(p.strip()) for p in a.inputs.split(",") if p.strip()], a.out, a.extraction_date,
                        read_pm_patients(a.pm_patients), a.created_cutoff,
                        OnaScope(read_users(a.ona_users), read_billed(a.billed_dx)))
    except (BuildError, ScopeError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    print(*(f"{k}: {v}" for k, v in summary.items()), f"written to {a.out}", sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
