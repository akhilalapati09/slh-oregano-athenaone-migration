"""Validation sample for the athena Preview: tag every patient of a clinical extract with the scenarios (use cases) their rows
exercise, pick a small sample (100-150) that covers every scenario at least `per_scenario` times, and copy only those
patients' rows into a new raw folder so the athena files can be built for them alone.

    py -m oregon_sync.tools.validation_sample --in <raw folder> --out <sample folder>
          [--eligible patients.csv] [--per-scenario 2] [--target 100] [--cap 150]

Scenarios come from the athena builder itself (every default rule, every exclusion reason, every output file / notes section
/ vital name a row lands in) plus patient traits (deceased, restricted chart, several charts, other practice ID ...) and data
shapes that break files (quotes, line breaks, non-ASCII, long notes). A doubt is a scenario: if a rule is a guess, a patient
who hits it is in the sample, so the Preview shows the result.

--eligible limits the pool (e.g. the patients who have documents owned or signed by a user on the client's user list): a CSV
with a column 'mrn' (EHR MRN) or 'pm_id' (PM PatientId).

Output: scenarios.csv (counts only, shareable), sample_patients.csv (MRN, PM id, scenarios - PHI, local only), raw/ (the
sample's rows, PHI) and athena/ (the athena files built from raw/, PHI). Nothing patient-level is printed."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from oregon_sync.tools import athena_clinical as ac

NOTE_MAX = ac.NOTE_MAX
HIGH_VOLUME_SHARE = 0.01                      # top 1 % of patients by row count
TEXT_COLUMNS = ("Problem Note", "Note", "Notes", "Sig", "Medication Name", "Allergy Name", "Genus Name", "Procedure")
REPORT_COLUMNS = ("category", "scenario", "description", "patients_in_data", "patients_in_sample", "covered")

TRAITS = {   # fixed patient / data-shape scenarios: listed even when no patient has them ("NOT IN DATA")
    "PT_ACTIVE": "Active patient (EHR status A)",
    "PT_INACTIVE": "Inactive patient (EHR status I)",
    "PT_DECEASED": "Deceased patient (EHR status X)",
    "PT_OBSOLETE_CHART_ONLY": "Only an obsolete (merged) chart is linked to the PM patient (status O)",
    "PT_SEVERAL_CHARTS": "PM patient linked to more than one live EHR chart",
    "PT_RESTRICTED_CHART": "Restricted / sensitive chart in the legacy EHR",
    "PT_HOME_LOCATION_UNEXPECTED": "Home location of care is not one of the shared practice locations",
    "PT_OTHER_PRACTICE_ID": "Chart also carries another practice's / system's external ID",
    "PT_CHART_MERGED": "Chart took part in a chart merge",
    "PT_NO_CLINICAL_DATA": "Patient has a chart but no clinical rows at all (only the scope row)",
    "PT_HIGH_VOLUME": "Patient in the top 1 % by number of clinical rows",
    "NAME_SPECIAL_CHARS": "Patient name with an apostrophe, hyphen or space",
    "NAME_NON_ASCII": "Patient name with non-ASCII characters (accents ...)",
    "TXT_QUOTE_OR_COMMA": "Clinical text containing quotes or commas (CSV quoting)",
    "TXT_LINE_BREAK": "Clinical text containing a line break",
    "TXT_NON_ASCII": "Clinical text with non-ASCII characters",
    "NOTE_TRUNCATED": "A notes section long enough to be shortened to athena's 4,000 characters",
    "NOTE_UNDATED_ITEM": "A note item with no clinical date (dated by entry date or 'date unknown')",
    # data quality: values athena may reject or that look wrong
    "DQ_FUTURE_DATE": "A clinical date after the extraction date (athena rejects / blanks future dates)",
    "DQ_DATE_BEFORE_BIRTH": "A clinical date (1900 or later) before the patient's date of birth",
    "DQ_VERY_OLD_DATE": "A clinical date before 1900 (typo or placeholder date)",
    "DQ_END_BEFORE_START": "A problem end date or medication stop date earlier than its start date",
    "DQ_STATUS_CONFLICT": "An active problem / medication that has an end / stop date",
    "DQ_VITAL_IMPLAUSIBLE": "A vital outside a plausible range (e.g. weight > 1,000 lb, temperature outside 85-113 F)",
    "DQ_BP_INVALID": "A blood pressure not in 'systolic/diastolic' form, or systolic not above diastolic",
    "DQ_ICD10_FORMAT": "An ICD-10 code that does not have the ICD-10 shape (letter, 2 characters, optional .xxxx)",
    "DQ_SNOMED_FORMAT": "A SNOMED code that is not 6-18 digits",
    "DQ_NDC_FORMAT": "An NDC code that is not 11 digits",
    "DQ_CVX_CPT_FORMAT": "A vaccine code that is not a 1-3 digit CVX or a 5-digit CPT code",
    "DQ_HIDDEN_CHARACTERS": "Tabs or control characters in clinical text",
    # data integrity: nothing lost, duplicated or mismatched
    "DQ_DUPLICATE_ROW": "The same item twice for one patient (same code and date) - athena's duplicate check",
    "DQ_VITALS_SAME_DAY": "The same vital recorded more than once on one day",
    "DQ_NOT_IN_STAGE1": "EHR MRN not in the Stage 1 demographics load (athena would not find the patient)",
    "DQ_NAME_MISMATCH_STAGE1": "Last or first name differs from the Stage 1 demographics load",
    "DQ_DOB_MISMATCH_STAGE1": "Date of birth differs from the Stage 1 demographics load",
    "DQ_SEX_MISMATCH_STAGE1": "Sex differs from the Stage 1 demographics load",
    "DQ_DECEASED_WITH_ACTIVE_DATA": "Deceased patient with an active problem or medication",
    "DQ_FIELD_TOO_LONG": "A structured name over 255 characters or a note / sig over 4,000 characters",
    # completeness: what is in the old EHR must be in athena
    "DQ_PM_ID_MISMATCH_STAGE1": "The chart's PM PatientId differs from the Legacy Patient ID loaded in Stage 1",
    "DQ_IDENTITY_DIFFERS_ACROSS_FILES": "Name, DOB or sex on a clinical row differs from the patient's scope row",
    "DQ_ROWS_WITHOUT_SCOPE": "Clinical rows for an EHR MRN that is not in the patient scope (orphan rows)",
    "DQ_STAGE1_PATIENT_NOT_EXTRACTED": "Patient loaded in Stage 1 with an EHR MRN but absent from the clinical extract",
    "DQ_ATHENA_DUPLICATE_KEY": "Same allergy / problem code twice for a patient - athena's duplicate check keeps one",
    "DQ_ACTIVE_AND_INACTIVE_SAME_CODE": "Same medication / problem code both active and inactive - athena keeps one",
    "DQ_SEX_UNKNOWN": "Sex blank or not F / M on the patient's scope row (patient match risk)",
}
STAGE1_CHECKS = frozenset({"DQ_NOT_IN_STAGE1", "DQ_NAME_MISMATCH_STAGE1", "DQ_DOB_MISMATCH_STAGE1",
                           "DQ_SEX_MISMATCH_STAGE1", "DQ_PM_ID_MISMATCH_STAGE1", "DQ_STAGE1_PATIENT_NOT_EXTRACTED"})
ATHENA_DUP_CODE = {"EHR_S01_problems": ("Problem Code Type", "Problem Code"),
                   "EHR_S03_allergies": ("Allergy Concept Type", "Allergy Code")}
STATUS_CODE = {"EHR_S01_problems": ("Problem Code",), "EHR_S02_medications": ("Medication ID", "Medication Name")}
DATE_COLUMNS = {"EHR_S01_problems": ("Start Date", "End Date"),
                "EHR_S02_medications": ("Fill Date", "Start Date", "Stop Date"),
                "EHR_S03_allergies": ("Onset Date",), "EHR_S04_immunizations": ("Administered Date",),
                "EHR_S05_vitals_A": ("Date Recorded",), "EHR_S06_social_history_A": ("Note Date",),
                "EHR_S07_family_history": ("Note Date",), "EHR_S08_surgical_history": ("Surgery Date",)}
SPANS = {"EHR_S01_problems": ("Start Date", "End Date"), "EHR_S02_medications": ("Start Date", "Stop Date")}
DUPLICATE_KEYS = {"EHR_S01_problems": ("Problem Code", "Problem Note", "Start Date"),
                  "EHR_S02_medications": ("Medication ID", "Medication Name", "Start Date"),
                  "EHR_S03_allergies": ("Allergy Code", "Allergy Name", "Onset Date"),
                  "EHR_S04_immunizations": ("Genus ID", "Genus Name", "Administered Date"),
                  "EHR_S05_vitals_A": ("Vital Name", "Value", "Date Recorded", "Time Recorded"),
                  "EHR_S08_surgical_history": ("Procedure", "Surgery Date")}
SHORT_LIMIT, LONG_LIMIT = 255, 4000
SHORT_FIELDS = ("Medication Name", "Allergy Name", "Genus Name", "Procedure")
LONG_FIELDS = ("Problem Note", "Note", "Notes", "Sig")
VITAL_RANGES = {("Weight", "lbs"): (0.5, 1000), ("Weight", "kg"): (0.2, 455), ("Height", "in"): (8, 100),
                ("Height", "cm"): (20, 255), ("Temperature", "F"): (85, 113), ("Temperature", "C"): (29, 45),
                ("Head Circumference", "in"): (8, 30), ("Head Circumference", "cm"): (20, 76),
                ("Pulse Rate", ""): (20, 300), ("Respiration Rate", ""): (4, 80), ("O2 Saturation", ""): (50, 100),
                ("BMI", ""): (5, 100)}
_ICD10 = re.compile(r"[A-TV-Z][0-9][0-9A-Z](\.[0-9A-Z]{1,4})?")
_HIDDEN = re.compile(r"[\x00-\x09\x0b\x0c\x0e-\x1f]")                # tab + control characters, not CR / LF
UNIVERSAL = frozenset({"ALL_MATCH_KEY", "ALL_FULL_HISTORY", "NOTE_ONE_PER_SECTION"})   # every row: no patient to pick
_STATUS = {"A": "PT_ACTIVE", "I": "PT_INACTIVE", "X": "PT_DECEASED", "O": "PT_OBSOLETE_CHART_ONLY"}
_RULES = {d.id: d for d in ac.DEFAULTS}


def _category(tag: str) -> str:
    return tag.split("_", 1)[0]


def describe(tag: str) -> str:
    if tag in TRAITS:
        return TRAITS[tag]
    if tag in _RULES:
        return f"{_RULES[tag].data_type}: {_RULES[tag].rule}"
    kind, _, rest = tag.partition("_")
    return {"EXC": f"Row excluded with reason {rest}", "OUT": f"Row lands in {rest.replace('_', ' ')}",
            "VITAL": f"Vital '{rest.replace('_', ' ')}' loaded as structured"}.get(kind, tag)


def _trait_tags(row: dict[str, str]) -> set[str]:
    tags = {_STATUS[s]} if (s := (row.get("src_ehr_status") or "A").strip().upper()) in _STATUS else set()
    if ac.norm_number(row.get("src_live_charts_for_pm_id", "") or "1") not in ("", "0", "1"):
        tags.add("PT_SEVERAL_CHARTS")
    if row.get("restricted_chart", "").upper() == "Y":
        tags.add("PT_RESTRICTED_CHART")
    if row.get("home_location_expected", "").upper() == "N":
        tags.add("PT_HOME_LOCATION_UNEXPECTED")
    if row.get("other_id_spaces", "").strip():
        tags.add("PT_OTHER_PRACTICE_ID")
    if ac.norm_number(row.get("chart_merges", "") or "0") not in ("", "0"):
        tags.add("PT_CHART_MERGED")
    return tags


def _shape_tags(row: dict[str, str]) -> set[str]:
    tags = set()
    names = row.get("Last Name", "") + row.get("First Name", "")
    if any(c in names for c in "'- "):
        tags.add("NAME_SPECIAL_CHARS")
    if not names.isascii():
        tags.add("NAME_NON_ASCII")
    text = "".join(row.get(c, "") for c in TEXT_COLUMNS)
    if '"' in text or "," in text:
        tags.add("TXT_QUOTE_OR_COMMA")
    if "\n" in text or "\r" in text:
        tags.add("TXT_LINE_BREAK")
    if not text.isascii():
        tags.add("TXT_NON_ASCII")
    return tags


def code_flags(key: str, row: dict[str, str]) -> set[str]:
    """Code-shape checks per query (pure)."""
    flags = set()
    if key == "EHR_S01_problems":
        kind, code = row.get("Problem Code Type", "").upper(), ac.norm_number(row.get("Problem Code", ""))
        if code and kind == "SNOMED" and not re.fullmatch(r"\d{6,18}", code):
            flags.add("DQ_SNOMED_FORMAT")
        icds = [c.strip() for c in re.split(r"[;,]", row.get("ICD-10 Codes", "")) if c.strip()]
        if code and kind.startswith("ICD"):
            icds.append(code)
        if any(not _ICD10.fullmatch(c.upper()) for c in icds):
            flags.add("DQ_ICD10_FORMAT")
    elif key == "EHR_S02_medications" and row.get("Concept Type", "").upper() == "NDC":
        if not re.fullmatch(r"\d{11}", ac.norm_number(row.get("Medication ID", ""))):
            flags.add("DQ_NDC_FORMAT")
    elif key == "EHR_S04_immunizations" and (code := ac.norm_number(row.get("Genus ID", ""))):
        kind = row.get("Concept Type", "").upper()
        if (kind == "CVX" and not re.fullmatch(r"\d{1,3}", code)) or (kind == "CPT" and not re.fullmatch(r"\d{5}", code)):
            flags.add("DQ_CVX_CPT_FORMAT")
    return flags


def vital_flags(row: dict[str, str]) -> set[str]:
    """Plausibility of one vitals row (pure). Blood pressure: 'sys/dia' with sys > dia, within 50-300 / 20-200."""
    name, value = row.get("Vital Name", ""), (row.get("Value") or "").strip()
    if not value:
        return set()
    if name == "Blood Pressure":
        m = re.fullmatch(r"(\d{2,3})\s*/\s*(\d{2,3})", value)
        ok = m and 50 <= int(m[1]) <= 300 and 20 <= int(m[2]) <= 200 and int(m[1]) > int(m[2])
        return set() if ok else {"DQ_BP_INVALID"}
    try:
        number = float(value)
    except ValueError:
        return set()                                    # non-numeric values are already an exclusion scenario
    unit = (ac.norm_unit(name, row.get("Units", "")) or "") if name in ac._UNIT_REQUIRED else ""
    limits = VITAL_RANGES.get((name, unit))
    return {"DQ_VITAL_IMPLAUSIBLE"} if limits and not limits[0] <= number <= limits[1] else set()


def _is_active(key: str, row: dict[str, str]) -> bool:
    status = ac.norm_number(row.get("Status", "")).upper()
    return status.startswith("ACTIVE") if key == "EHR_S01_problems" else status == "1"


def quality_flags(key: str, row: dict[str, str], as_of: str) -> set[str]:
    """Row-level data quality checks (pure): dates, spans, status, codes, vitals, characters, field lengths."""
    flags = code_flags(key, row)
    dob = ac._ymd(row["DOB"]) if ac.valid_date(row.get("DOB", "")) else ""
    for column in DATE_COLUMNS.get(key, ()):
        if not ac.valid_date(value := row.get(column, "")):
            continue
        ymd = ac._ymd(value)
        if ymd > ac._ymd(as_of):
            flags.add("DQ_FUTURE_DATE")
        if ymd < "19000101":
            flags.add("DQ_VERY_OLD_DATE")
        elif dob and ymd < dob:
            flags.add("DQ_DATE_BEFORE_BIRTH")
    if key in SPANS:
        start, end = (row.get(c, "") for c in SPANS[key])
        if ac.valid_date(start) and ac.valid_date(end) and ac._ymd(end) < ac._ymd(start):
            flags.add("DQ_END_BEFORE_START")
        if ac.valid_date(end) and _is_active(key, row):
            flags.add("DQ_STATUS_CONFLICT")
    if key == "EHR_S05_vitals_A":
        flags |= vital_flags(row)
    if any(_HIDDEN.search(row.get(c, "")) for c in TEXT_COLUMNS):
        flags.add("DQ_HIDDEN_CHARACTERS")
    too_long = any(len(row.get(c, "")) > SHORT_LIMIT for c in SHORT_FIELDS) or \
        any(len(row.get(c, "")) > LONG_LIMIT for c in LONG_FIELDS)
    if too_long:
        flags.add("DQ_FIELD_TOO_LONG")
    return flags


def _identity(r: dict[str, str]) -> tuple[str, str, str, str]:
    sex = (r.get("Legal Sex") or r.get("Sex") or "").strip().upper()[:1]
    return (r.get("Last Name", "").strip().upper(), r.get("First Name", "").strip().upper(), r.get("DOB", "").strip(), sex)


def load_stage1(path: Path) -> dict[str, tuple[str, str, str, str, str]]:
    """EHR MRN -> (last, first, DOB, sex, PM id) from the Stage 1 Demographicsmatch file (Legacy EHR ID in record number 2,
    Legacy Patient ID in record number 1)."""
    out = {}
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            mrn = ac.norm_number(r.get("Client Record Number 2", ""))
            if r.get("Record Number Category 2") == ac.RECORD_CATEGORY and mrn:
                pm = r.get("Client Record Number 1", "").strip() if r.get("Record Number Category 1") == "Legacy Patient ID" else ""
                out[mrn] = (*_identity(r), pm)
    return out


def stage1_flags(row: dict[str, str], stage1: dict[str, tuple[str, str, str, str, str]]) -> set[str]:
    loaded = stage1.get(ac.patient_of(row)["mrn"])
    if loaded is None:
        return {"DQ_NOT_IN_STAGE1"}
    here, flags = _identity(row), set()
    pm = row.get("Client Record Number 1", "").strip()
    if loaded[4] and pm and pm != loaded[4]:
        flags.add("DQ_PM_ID_MISMATCH_STAGE1")
    if here[:2] != loaded[:2]:
        flags.add("DQ_NAME_MISMATCH_STAGE1")
    if here[2] != loaded[2]:
        flags.add("DQ_DOB_MISMATCH_STAGE1")
    if here[3] != loaded[3]:
        flags.add("DQ_SEX_MISMATCH_STAGE1")
    return flags


def _outcome_tags(out: ac.Outcome) -> set[str]:
    tags = set(out.defaults)
    if out.kind == ac.STRUCTURED:
        tags.add(f"OUT_{out.target}")
        if out.target == "Vitals":
            tags.add("VITAL_" + out.data.get("Vital Name", "").replace(" ", "_"))
    elif out.kind == ac.NOTE:
        tags.add(f"OUT_NOTE_{out.note.section}")
        if out.note.kind == "entered" and out.note.date:
            tags |= {"NOTE_UNDATED_ITEM", "NOTE_DATE_ENTERED"}
        elif not out.note.date:
            tags |= {"NOTE_UNDATED_ITEM", "NOTE_DATE_UNKNOWN"}
    else:
        tags.add(f"EXC_{out.reason}")
    return tags


def scan(folders: list[Path], as_of: str | None = None,
         stage1: dict[str, tuple[str, str, str, str, str]] | None = None) -> tuple[dict[str, set[str]], dict[str, dict]]:
    """Every patient (EHR MRN) -> the scenarios their rows exercise; plus per patient the PM id and clinical row count.
    as_of = extraction date for the future-date check (default today); stage1 = load_stage1(...) for the identity checks.
    Duplicate / same-day checks run per batch file: all of a patient's rows of one query are in one batch file."""
    as_of = as_of or date.today().strftime("%m/%d/%Y")
    inputs, _ = ac.discover(ac.batch_folders(folders))
    tags: dict[str, set[str]] = defaultdict(set)
    info: dict[str, dict] = defaultdict(lambda: {"pm": "", "rows": 0})
    note_len: Counter = Counter()
    scope: dict[str, tuple[str, str, str, str]] = {}           # EHR MRN -> identity on the scope row
    for key in sorted(inputs):
        rule = ac.QUERIES[key]
        for _, path in inputs[key]:
            seen: set[tuple] = set()
            same_day: Counter = Counter()
            codes: set[tuple] = set()
            statuses: dict[tuple, set[bool]] = defaultdict(set)
            for row in ac.read_rows(path, rule.required):
                mrn = ac.patient_of(row)["mrn"]
                if not mrn:
                    continue
                out = ac.classify(key, row)
                t = tags[mrn]
                t |= _outcome_tags(out) | _shape_tags(row) | quality_flags(key, row, as_of)
                if key == "EHR_S00_patient_scope":
                    t |= _trait_tags(row)
                    info[mrn]["pm"] = row.get("Client Record Number 1", "")
                    scope[mrn] = _identity(row)
                    if scope[mrn][3] not in ("F", "M"):
                        t.add("DQ_SEX_UNKNOWN")
                    if stage1 is not None:
                        t |= stage1_flags(row, stage1)
                    continue
                info[mrn]["rows"] += 1
                if mrn in scope and _identity(row) != scope[mrn]:
                    t.add("DQ_IDENTITY_DIFFERS_ACROSS_FILES")
                if key in ATHENA_DUP_CODE and out.kind == ac.STRUCTURED:
                    code = (mrn, *(out.data.get(c, "") for c in ATHENA_DUP_CODE[key]))
                    if code in codes:
                        t.add("DQ_ATHENA_DUPLICATE_KEY")
                    codes.add(code)
                if key in STATUS_CODE:
                    item = (mrn, *(row.get(c, "") for c in STATUS_CODE[key]))
                    statuses[item].add(_is_active(key, row))
                    if len(statuses[item]) == 2:
                        t.add("DQ_ACTIVE_AND_INACTIVE_SAME_CODE")
                if "PT_DECEASED" in t and key in SPANS and _is_active(key, row):
                    t.add("DQ_DECEASED_WITH_ACTIVE_DATA")
                if key in DUPLICATE_KEYS:
                    ident = (mrn, *(row.get(c, "") for c in DUPLICATE_KEYS[key]))
                    if ident in seen:
                        t.add("DQ_DUPLICATE_ROW")
                    seen.add(ident)
                if key == "EHR_S05_vitals_A" and ac.valid_date(row.get("Date Recorded", "")):
                    day = (mrn, row.get("Vital Name", ""), row["Date Recorded"])
                    same_day[day] += 1
                    if same_day[day] == 2:
                        t.add("DQ_VITALS_SAME_DAY")
                if out.kind == ac.NOTE:
                    note_len[(mrn, out.note.section)] += len(out.note.label) + len(out.note.text) + 20
    for mrn in [m for m in tags if m not in scope]:
        tags[mrn].add("DQ_ROWS_WITHOUT_SCOPE")
    for mrn, loaded in (stage1 or {}).items():
        if mrn not in scope:
            tags[mrn].add("DQ_STAGE1_PATIENT_NOT_EXTRACTED")
            info[mrn]["pm"] = loaded[4]
    for (mrn, _section), n in note_len.items():
        if n > NOTE_MAX:
            tags[mrn].add("NOTE_TRUNCATED")
    ranked = sorted(info.values(), key=lambda i: i["rows"], reverse=True)
    floor = ranked[max(0, int(len(ranked) * HIGH_VOLUME_SHARE) - 1)]["rows"] if ranked else 0
    for mrn, i in info.items():
        if i["rows"] == 0:
            tags[mrn].add("PT_NO_CLINICAL_DATA")
        elif floor and i["rows"] >= floor:
            tags[mrn].add("PT_HIGH_VOLUME")
    return dict(tags), dict(info)


def _order(mrn: str) -> str:
    return hashlib.sha256(mrn.encode()).hexdigest()          # stable pseudo-random order, never input order


def select(tags: dict[str, set[str]], per_scenario: int = 2, target: int = 100, cap: int = 150) -> list[str]:
    """Greedy set cover: each scenario wants min(per_scenario, patients who have it) sample patients; then fill up to target
    with other patients in a stable pseudo-random order. Never more than cap. Deterministic."""
    population = Counter(t for ts in tags.values() for t in ts)
    need = {t: min(per_scenario, n) for t, n in population.items()}
    pool = sorted(tags, key=_order)
    picked: list[str] = []
    while len(picked) < cap and any(need.values()):
        best, gain = None, 0
        for mrn in pool:
            g = sum(1 for t in tags[mrn] if need.get(t))
            if g > gain:
                best, gain = mrn, g
        if best is None:
            break
        picked.append(best)
        pool.remove(best)
        for t in tags[best]:
            if need.get(t):
                need[t] -= 1
    for mrn in pool:
        if len(picked) >= min(target, cap):
            break
        picked.append(mrn)
    return picked


def scenario_rows(tags: dict[str, set[str]], sample: list[str], unchecked: frozenset[str] = frozenset()) -> list[dict]:
    population = Counter(t for ts in tags.values() for t in ts)
    in_sample = Counter(t for m in sample for t in tags.get(m, ()))
    every = set(population) | set(TRAITS) | set(_RULES)
    rows = []
    for tag in sorted(every, key=lambda t: (_category(t), t)):
        n, s = population.get(tag, 0), in_sample.get(tag, 0)
        rows.append({"category": _category(tag), "scenario": tag, "description": describe(tag), "patients_in_data": n,
                     "patients_in_sample": s,
                     "covered": "ALL ROWS" if tag in UNIVERSAL else "NOT CHECKED" if tag in unchecked
                     else "NOT IN DATA" if n == 0 else ("YES" if s else "NO")})
    return rows


def subset(folders: list[Path], mrns: set[str], out: Path) -> dict[str, int]:
    """Copy only the sample patients' rows of every extract file (same header, same batch folders) into out/. Lookup files
    are skipped. Returns rows kept per query key."""
    kept: Counter = Counter()
    for batch in ac.batch_folders(folders):
        for path in sorted(batch.iterdir()):
            m = ac._FILE.fullmatch(path.name) if path.is_file() else None
            if not m or m.group(1) not in ac.QUERIES:
                continue
            key = m.group(1)
            opener = gzip.open if path.name.lower().endswith(".gz") else open
            with opener(path, "rt", encoding="utf-8-sig", newline="") as fh:
                reader = csv.reader(fh)
                header = next(reader, None) or []
                at = header.index("src_ehr_mrn")
                rows = [r for r in reader if len(r) > at and ac.norm_number(r[at]) in mrns]
            if not rows:
                continue
            target = out / batch.name / f"{key}.csv.gz"
            target.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(target, "wt", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(header)
                w.writerows(rows)
            kept[key] += len(rows)
    return dict(kept)


CHECKLIST_SECTIONS = tuple(sorted(ac.NOTE_SECTIONS))
CHECKLIST_COLUMNS = ("ehr_mrn", "pm_id", "last_name", "first_name", "dob", *ac.STRUCTURED_TARGETS,
                     *(f"note_{s}" for s in CHECKLIST_SECTIONS), "excluded", "excluded_reasons",
                     "athena_matches_old_ehr", "reviewer_comments")


def checklist(folders: list[Path], pm_by_mrn: dict[str, str]) -> list[dict]:
    """Per sample patient, what athena should show: structured rows per athena file, note items per Notes section and the
    rows left out (with reasons), for a side-by-side check of the athena chart against the old EHR chart. The last two
    columns are left blank for the reviewer. PHI: local only."""
    inputs, _ = ac.discover(ac.batch_folders(folders))
    rows: dict[str, dict] = {}
    reasons: dict[str, Counter] = defaultdict(Counter)
    for key in sorted(inputs):
        for _, path in inputs[key]:
            for row in ac.read_rows(path, ac.QUERIES[key].required):
                mrn = ac.patient_of(row)["mrn"]
                if mrn not in pm_by_mrn:
                    continue
                r = rows.setdefault(mrn, {c: 0 for c in CHECKLIST_COLUMNS} | {
                    "ehr_mrn": mrn, "pm_id": pm_by_mrn[mrn], "last_name": row.get("Last Name", ""),
                    "first_name": row.get("First Name", ""), "dob": row.get("DOB", ""), "excluded_reasons": "",
                    "athena_matches_old_ehr": "", "reviewer_comments": ""})
                out = ac.classify(key, row)
                if out.kind == ac.STRUCTURED:
                    r[out.target] += 1
                elif out.kind == ac.NOTE:
                    r[f"note_{out.note.section}"] += 1
                elif out.reason != "SCOPE_ROW_NO_CLINICAL_DATA":
                    r["excluded"] += 1
                    reasons[mrn][out.reason] += 1
    for mrn, r in rows.items():
        r["excluded_reasons"] = "; ".join(f"{k} {n}" for k, n in sorted(reasons[mrn].items()))
    return [rows[m] for m in sorted(rows, key=_order)]


def _eligible(path: Path, info: dict[str, dict]) -> set[str]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        cols = set(reader.fieldnames or ())
        if "mrn" in cols:
            return {ac.norm_number(r["mrn"]) for r in reader}
        if "pm_id" in cols:
            pms = {r["pm_id"].strip() for r in reader}
            return {m for m, i in info.items() if i["pm"] in pms}
    raise ac.BuildError("ELIGIBLE_COLUMNS", f"{path.name} needs a column 'mrn' or 'pm_id'")


def _write(path: Path, header, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(header))
        w.writeheader()
        w.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inputs", required=True, help="raw extract folder(s), comma separated")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--eligible", type=Path, default=None)
    ap.add_argument("--per-scenario", type=int, default=2)
    ap.add_argument("--target", type=int, default=100)
    ap.add_argument("--cap", type=int, default=150)
    ap.add_argument("--stage1", type=Path, default=None, help="Stage 1 demographicsmatch.csv: identity checks + name / DOB / sex from PM in the athena files")
    ap.add_argument("--as-of", default=None, help="extraction date MM/DD/YYYY for the future-date check (default today)")
    a = ap.parse_args(argv)
    folders = [Path(p) for p in a.inputs.split(",") if p]
    try:
        tags, info = scan(folders, a.as_of, load_stage1(a.stage1) if a.stage1 else None)
        pool = tags
        if a.eligible:
            allowed = _eligible(a.eligible, info)
            pool = {m: t for m, t in tags.items() if m in allowed}
        sample = select(pool, a.per_scenario, a.target, a.cap)
        rows = scenario_rows(pool, sample, frozenset() if a.stage1 else STAGE1_CHECKS)
        _write(a.out / "scenarios.csv", REPORT_COLUMNS, rows)
        _write(a.out / "sample_patients.csv", ("mrn", "pm_id", "clinical_rows", "scenario_count", "scenarios"),
               [{"mrn": m, "pm_id": info.get(m, {}).get("pm", ""), "clinical_rows": info.get(m, {}).get("rows", 0),
                 "scenario_count": len(pool[m]), "scenarios": " ".join(sorted(pool[m]))} for m in sample])
        kept = subset(folders, set(sample), a.out / "raw")
        _write(a.out / "validation_checklist.csv", CHECKLIST_COLUMNS,
               checklist([a.out / "raw"], {m: info.get(m, {}).get("pm", "") for m in sample}))
        pm = ac.read_pm_patients(a.stage1) if a.stage1 else None      # PM is the master for name / DOB / sex
        built = ac.build([a.out / "raw"], a.out / "athena", pm_patients=pm)
    except ac.BuildError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    status = Counter(r["covered"] for r in rows)
    print(f"pool {len(pool)} patients; sample {len(sample)}; scenarios {len(rows)}: covered {status['YES']}, "
          f"all rows {status['ALL ROWS']}, not checked {status['NOT CHECKED']}, not covered {status['NO']}, not in data {status['NOT IN DATA']}")
    print(f"raw rows kept {sum(kept.values())}; athena rows in {built.get('rows_in', 0)} -> {a.out}")
    if not a.stage1:
        print("WARNING: no --stage1 - the athena files keep the EHR name / DOB / sex; not for athena (PM is the master)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
