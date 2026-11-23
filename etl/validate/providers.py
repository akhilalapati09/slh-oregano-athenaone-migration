"""Provider load files (DRAFT) from the ETL's provider_worksheet.csv.

athena has Provider and Referring Provider import types, but their column-level specification is a per-practice download
we do not have yet. Until it arrives these files use our own clear column names (PM fields + usage + a Validation column);
when the athena spec is received only the column mapping here changes - the selection and validation rules stay.
  provider_load_DRAFT.csv            doctors + resources (anything that is not a referring doctor), future appointments first
  referringprovider_load_DRAFT.csv   referring doctors"""
from __future__ import annotations

import csv
from pathlib import Path

from .rules import npi_valid

PROVIDER_COLUMNS = ["PM Provider ID", "PM Name", "PM Provider Type", "Last Name", "First Name", "Middle Name", "Suffix", "NPI",
                    "Specialty", "Active", "Future Appointments", "Appointments (all)", "Encounters",
                    "Patients (usual provider)", "Last Seen", "Proposed athena Scheduling Name", "Validation"]
REFERRING_COLUMNS = ["PM Provider ID", "PM Name", "Last Name", "First Name", "Middle Name", "Suffix", "NPI", "Specialty",
                     "Active", "Encounters", "Validation"]


def _int(v: str) -> int:
    return int(v) if (v or "").strip().isdigit() else 0


def _npi_issues(npi: str) -> list[str]:
    npi = (npi or "").strip()
    if not npi:
        return ["NPI_MISSING"]
    return [] if npi_valid(npi) else ["NPI_CHECK_DIGIT"]


def provider_validation(r: dict[str, str]) -> str:
    if r["PM Provider Type"] == "Resource":
        return "RESOURCE - client to choose athena schedule"
    issues = _npi_issues(r["NPI"])
    if not r["Last Name"].strip():
        issues.append("NAME_MISSING")
    if r["Active"].strip().upper() == "N" and _int(r["Future Appointments"]) > 0:
        issues.append("INACTIVE_WITH_FUTURE_APPOINTMENTS")
    return "; ".join(issues) or "OK"


def build(worksheet: Path, out_dir: Path) -> dict[str, int]:
    rows = list(csv.DictReader(worksheet.open(newline="", encoding="utf-8-sig")))
    prov = [r for r in rows if r["PM Provider Type"] != "Referring doctor"]
    ref = [r for r in rows if r["PM Provider Type"] == "Referring doctor"]
    prov.sort(key=lambda r: (r["PM Provider Type"] != "Doctor", -_int(r["Future Appointments"]),
                             -_int(r["Appointments (all)"]), r["PM Name (crosswalk key)"]))
    ref.sort(key=lambda r: (-_int(r["Encounters"]), r["PM Name (crosswalk key)"]))
    with (out_dir / "provider_load_DRAFT.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(PROVIDER_COLUMNS)
        for r in prov:
            w.writerow([r["PM Provider ID"], r["PM Name (crosswalk key)"], r["PM Provider Type"], r["Last Name"], r["First Name"],
                        r["Middle Name"], r["Suffix"], r["NPI"], r["Specialty"], r["Active"], r["Future Appointments"],
                        r["Appointments (all)"], r["Encounters"], r["Patients (usual provider)"], r["Last Seen"],
                        r["PM Name (crosswalk key)"], provider_validation(r)])
    with (out_dir / "referringprovider_load_DRAFT.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(REFERRING_COLUMNS)
        for r in ref:
            w.writerow([r["PM Provider ID"], r["PM Name (crosswalk key)"], r["Last Name"], r["First Name"], r["Middle Name"],
                        r["Suffix"], r["NPI"], r["Specialty"], r["Active"], r["Encounters"],
                        "; ".join(_npi_issues(r["NPI"])) or "OK"])
    return {"provider": len(prov), "referring_provider": len(ref)}
