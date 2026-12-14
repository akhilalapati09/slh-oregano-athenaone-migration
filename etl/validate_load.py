"""Validates one ETL run's athena load files against the athena import specifications + across files, and builds the
provider load files (DRAFT). READ-ONLY on the inputs. The report holds counts, column names and issue codes only - no
patient values - so it can be shared.

    python etl\\validate_load.py Exports\\Run14           -> Exports\\Run14\\validation_report_<ts>.txt and .xlsx (+ provider DRAFT files)
Exit code 0 = no error that athena would reject, 1 = rejections expected (see the report), 2 = bad input folder.

Checks per file with an athena spec (Demographicsmatch, Patientinsurance, Appointment, Clientrecordnumber):
  headers exactly as the spec (order; extra 'Record Number Category N' / 'Client Record Number N' pairs allowed),
  Required columns not blank, max length, formats (dates, sex, phone, state, ZIP, time, duration, NPI, literal 'NULL').
Across files: every patient in insurance / appointments / encounters / CRN exists in Demographicsmatch, no duplicate match
key, Record Number Category values, CRN Legacy EHR ID rows = Demographicsmatch pair 2, providers on future appointments
present in the provider file with a valid NPI.
Documents files (documents/Documents_NNNN.csv from oregon_sync/controller/athena_documents.py, spec 'Document'): the spec
checks plus Document Date/Time MM/DD/YYYY HH24:MI not in the future, category in etl/meta/athena_document_categories.csv,
s3:// link to an accepted file type, no label for Encounter / Medical Record / Cover Sheet / Prescription categories,
Department in the department crosswalk - while that crosswalk is empty: one warning DEPARTMENT_CROSSWALK_EMPTY, not per row.
A folder with only Documents files (no demographicsmatch.csv) is validated as such."""
from __future__ import annotations

import collections
import csv
import datetime
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from validate import providers, rules  # noqa: E402
from validate.spec import load_cache  # noqa: E402

csv.field_size_limit(2 ** 31 - 1)
SPEC_FILES = {"demographicsmatch.csv": "Demographicsmatch", "patientinsurance.csv": "Patientinsurance",
              "appointment_future.csv": "Appointment", "appointment_history.csv": "Appointment",
              "clientrecordnumber.csv": "Clientrecordnumber"}
PATIENT_KEY = {"demographicsmatch.csv": "Client Record Number 1", "patientinsurance.csv": "Client Record Number 1",
               "appointment_future.csv": "Client Record Number", "appointment_history.csv": "Client Record Number",
               "encounter_history.csv": "Client Record Number"}
PM_CATEGORY, EHR_CATEGORY = "Legacy Patient ID", "Legacy EHR ID"
# issues athena rejects the row for; everything else is reported as a warning (value dropped / informational)
REJECTING = {"REQUIRED_BLANK", "BAD_DATE", "BAD_TIME", "BAD_INTEGER", "LITERAL_NULL", "BAD_DATETIME", "FUTURE_DATE",
             "BAD_CATEGORY", "BAD_LINK"}
XW_DIR = Path(__file__).resolve().parent / "ref" / "oregano"
DOCUMENT_CATEGORIES = Path(__file__).resolve().parent / "meta" / "athena_document_categories.csv"
DOCUMENT_GLOBS = ("documents/Documents_*.csv", "Documents_*.csv")
LOOKUPS = {  # (athena file, column) -> crosswalk whose athena values are the only accepted inputs
    ("Appointment", "Department"): "department", ("Appointment", "Provider Name"): "provider",
    ("Appointment", "Appointment Type"): "appt_type", ("Demographicsmatch", "Primary Department"): "department",
    ("Demographicsmatch", "Usual Provider"): "provider", ("Demographicsmatch", "Race"): "race",
    ("Demographicsmatch", "Race2"): "race", ("Demographicsmatch", "Race3"): "race",
    ("Demographicsmatch", "Ethnicity 1"): "ethnicity", ("Demographicsmatch", "Primary Language"): "language",
    ("Demographicsmatch", "Referral Source"): "referral_source", ("Document", "Department"): "department"}
# athena values the ETL sends when PM has no value (30_xform_patient): valid without a crosswalk row
DEFAULTS = {("Demographicsmatch", "Race"): "Patient Declined", ("Demographicsmatch", "Ethnicity 1"): "Patient Declined",
            ("Demographicsmatch", "Primary Language"): "Patient Declined"}


def crosswalk_values(xw: str) -> set[str]:
    p = XW_DIR / f"{xw}.csv"
    if not p.exists():
        return set()
    with p.open(newline="", encoding="utf-8-sig") as fh:
        return {r["athena_value"].strip() for r in csv.DictReader(fh) if (r.get("athena_value") or "").strip()}


def lookups_for(spec) -> dict[str, set[str]]:
    return {col: crosswalk_values(xw) | ({DEFAULTS[name, col]} if (name, col) in DEFAULTS else set())
            for (name, col), xw in LOOKUPS.items() if spec and name == spec.name}


def document_categories() -> set[str]:
    with DOCUMENT_CATEGORIES.open(newline="", encoding="utf-8-sig") as fh:
        return {r["NAME"].strip() for r in csv.DictReader(fh) if (r.get("NAME") or "").strip()}


def document_files(folder: Path) -> list[Path]:
    return sorted({p for pattern in DOCUMENT_GLOBS for p in folder.glob(pattern)})


def is_reject(spec, col: str, code: str) -> bool:
    if code in REJECTING:
        return True
    return code == "UNMAPPED_PM_VALUE" and spec.columns.get(col) is not None and spec.columns[col].requirement == "Required"


def load_specs():
    return load_cache()


@dataclass
class FileResult:
    rows: int = 0
    headers: list[str] = field(default_factory=list)
    issues: collections.Counter = field(default_factory=collections.Counter)    # (column, code) -> rows
    rows_rejected: int = 0
    has_spec: bool = True
    rejecting: set = field(default_factory=set)     # (column, code) pairs athena rejects the row for
    warnings: list[str] = field(default_factory=list)   # file-level notes, e.g. DEPARTMENT_CROSSWALK_EMPTY


@dataclass
class Report:
    folder: str
    files: dict[str, FileResult] = field(default_factory=dict)
    cross: dict[str, int] = field(default_factory=dict)
    providers: dict[str, int] = field(default_factory=dict)
    missing_files: list[str] = field(default_factory=list)

    @property
    def rejections(self) -> int:
        return sum(f.rows_rejected for f in self.files.values()) + sum(
            v for k, v in self.cross.items() if k.startswith("REJECT"))

    def render(self) -> str:
        out = [f"athena load validation  {datetime.datetime.now():%Y-%m-%d %H:%M}  folder: {self.folder}",
               "Counts, column names and issue codes only - no patient values.", ""]
        if self.missing_files:
            out.append("Missing files: " + ", ".join(self.missing_files))
        out.append("== Per file (athena spec checks)")
        for name, f in self.files.items():
            out.append(f"  {name}: {f.rows:,} rows | rows athena would REJECT: {f.rows_rejected:,}")
            for h in f.headers:
                out.append(f"     header  {h}")
            for code in f.warnings:
                out.append(f"     warn    {code} (reported once for the file, not per row)")
            for (col, code), n in sorted(f.issues.items(), key=lambda kv: -kv[1]):
                tag = "REJECT" if (col, code) in f.rejecting else "warn  "
                out.append(f"     {tag}  {col}: {code} {n:,}")
            if not f.has_spec:
                out.append("     no athena import spec (agreed format) - checked across files only")
            elif not f.headers and not f.issues and not f.warnings:
                out.append("     OK - headers match the spec, no issues")
        out.append("")
        out.append("== Across files")
        for k, v in self.cross.items():
            out.append(f"  {k}: {v:,}")
        out.append("")
        out.append("== Provider load files (DRAFT - athena Provider / Referring Provider spec not received yet)")
        for k, v in self.providers.items():
            out.append(f"  {k}: {v:,}")
        out.append("")
        out.append(f"Summary: rows athena would reject = {self.rejections:,}"
                   + ("  (see REJECT lines)" if self.rejections else "  - none"))
        return "\n".join(out) + "\n"


def _read(path: Path):
    fh = path.open(newline="", encoding="utf-8-sig")
    return fh, csv.DictReader(fh)


def check_file(path: Path, spec, extra=None) -> tuple[FileResult, list[dict]]:
    """extra: row -> more (column, code) issues (the Documents rules)."""
    res, keep = FileResult(), []
    fh, rd = _read(path)
    with fh:
        res.headers = rules.header_issues(list(rd.fieldnames or []), spec) if spec else []
        res.has_spec = spec is not None
        lk = lookups_for(spec)
        if spec is not None and spec.name == "Document" and not lk.get("Department"):
            lk.pop("Department", None)
            res.warnings.append("DEPARTMENT_CROSSWALK_EMPTY")
        for row in rd:
            res.rows += 1
            if spec:
                issues = rules.row_issues(row, spec, lk) + (extra(row) if extra else [])
                for i in issues:
                    res.issues[i] += 1
                    if is_reject(spec, *i):
                        res.rejecting.add(i)
                if any(is_reject(spec, c, code) for c, code in issues):
                    res.rows_rejected += 1
            keep.append({k: row.get(k, "") for k in ("Record Number Category", "Client Record Number",
                                                       "Record Number Category 1", "Client Record Number 1",
                                                       "Record Number Category 2", "Client Record Number 2")})
    return res, keep


def validate_documents(folder: Path, rep: Report, specs, now: datetime.datetime) -> None:
    categories = document_categories()
    for path in document_files(folder):
        res, _ = check_file(path, specs["Document"], lambda row: rules.document_issues(row, categories, now))
        rep.files[path.relative_to(folder).as_posix()] = res


def validate(folder: Path, now: datetime.datetime | None = None) -> Report:
    specs = load_specs()
    rep = Report(str(folder))
    validate_documents(folder, rep, specs, now or datetime.datetime.now())
    if not (folder / "demographicsmatch.csv").exists() and rep.files:
        return rep                                   # a Documents-only folder
    keys: dict[str, list[dict]] = {}
    for name in list(SPEC_FILES) + ["encounter_history.csv"]:
        p = folder / name
        if not p.exists():
            rep.missing_files.append(name)
            continue
        res, keep = check_file(p, specs.get(SPEC_FILES.get(name, "")))
        rep.files[name] = res
        keys[name] = keep

    demo = keys.get("demographicsmatch.csv", [])
    demo_ids = collections.Counter(r["Client Record Number 1"].strip() for r in demo)
    rep.cross["REJECT demographicsmatch: duplicate Client Record Number 1 (extra rows)"] = sum(
        n - 1 for n in demo_ids.values() if n > 1)
    rep.cross["demographicsmatch: rows with Record Number Category 1 other than Legacy Patient ID"] = sum(
        1 for r in demo if r["Record Number Category 1"].strip() != PM_CATEGORY)
    pair2 = {r["Client Record Number 2"].strip() for r in demo if r["Client Record Number 2"].strip()}
    rep.cross["demographicsmatch: pair 2 Category without number or number without category"] = sum(
        1 for r in demo if bool(r["Record Number Category 2"].strip()) != bool(r["Client Record Number 2"].strip()))
    for name, col in PATIENT_KEY.items():
        if name == "demographicsmatch.csv" or name not in keys:
            continue
        ids = {r[col].strip() for r in keys[name]}
        rep.cross[f"{name.removesuffix('.csv')}: patients not in demographicsmatch"] = len(ids - set(demo_ids))
    if "clientrecordnumber.csv" in keys:
        crn = keys["clientrecordnumber.csv"]
        pm = {r["Client Record Number"].strip() for r in crn if r["Record Number Category"].strip() == PM_CATEGORY}
        ehr = {r["Client Record Number"].strip() for r in crn if r["Record Number Category"].strip() == EHR_CATEGORY}
        rep.cross["clientrecordnumber: Legacy Patient ID rows not in demographicsmatch"] = len(pm - set(demo_ids))
        rep.cross["clientrecordnumber: demographicsmatch patients without a Legacy Patient ID row"] = len(set(demo_ids) - pm)
        rep.cross["clientrecordnumber: Legacy EHR ID values not equal to demographicsmatch pair 2"] = len(ehr ^ pair2)
        rep.cross["clientrecordnumber: rows with another category"] = sum(
            1 for r in crn if r["Record Number Category"].strip() not in (PM_CATEGORY, EHR_CATEGORY))

    ws = folder / "provider_worksheet.csv"
    if ws.exists():
        rep.providers.update(providers.build(ws, folder))
        for fname in ("provider_load_DRAFT.csv", "referringprovider_load_DRAFT.csv"):
            fh, rd = _read(folder / fname)
            with fh:
                rows = list(rd)
            for code, n in collections.Counter(r["Validation"] for r in rows).most_common():
                rep.providers[f"{fname}: {code}"] = n
            if fname == "provider_load_DRAFT.csv":
                fut = [r for r in rows if providers._int(r["Future Appointments"]) > 0]
                rep.providers["providers with FUTURE appointments"] = len(fut)
                rep.providers["  of those not 'OK' (need client action before appointments load)"] = sum(
                    1 for r in fut if r["Validation"] != "OK")
            npis = collections.Counter(r["NPI"].strip() for r in rows if r["NPI"].strip())
            rep.providers[f"{fname}: NPIs used by 2+ rows"] = sum(1 for n in npis.values() if n > 1)
    else:
        rep.missing_files.append("provider_worksheet.csv")
    return rep


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    folder = Path(argv[0]) if argv else None
    if not folder or not ((folder / "demographicsmatch.csv").exists() or document_files(folder)):
        print("usage: python etl\\validate_load.py <run folder with demographicsmatch.csv ... or documents/Documents_*.csv>")
        return 2
    rep = validate(folder)
    text = rep.render()
    stamp = f"{datetime.datetime.now():%Y%m%d_%H%M%S}"
    out = folder / f"validation_report_{stamp}.txt"
    out.write_text(text, encoding="utf-8")
    from validate import report_xlsx
    xl = report_xlsx.write(rep, folder, load_specs(), folder / f"validation_report_{stamp}.xlsx")
    print(text + f"report: {out}\nexcel:  {xl}")
    return 1 if rep.rejections else 0


if __name__ == "__main__":
    sys.exit(main())
