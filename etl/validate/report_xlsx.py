"""Excel version of the athena load validation report (counts, column names and issue codes only - no patient values,
except the provider sheets: provider names / NPI / specialty are workforce data, not PHI).
Sheets: Summary, Issues, Cross-file checks, Providers, Referring Providers, Client actions."""
from __future__ import annotations

import csv
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

F = "Arial"
HDR, HFONT = PatternFill("solid", fgColor="1F3864"), Font(name=F, bold=True, color="FFFFFF")
RED, AMBER, GREEN = (PatternFill("solid", fgColor=c) for c in ("F8CBAD", "FFE699", "C6EFCE"))
BODY, BOLD = Font(name=F, size=10), Font(name=F, size=10, bold=True)
BOX = Border(*(Side(style="thin", color="BFBFBF"),) * 4)
NUM = "#,##0;(#,##0);-"

MEANING = {
    "REQUIRED_BLANK": "Required by athena and blank",
    "UNMAPPED_PM_VALUE": "PM name sent; athena accepts only names/IDs from its own setup (crosswalk not filled)",
    "LITERAL_NULL": "The text 'NULL' instead of a value",
    "NULL_TEXT_IN_NAME": "Name is the text 'NULL' (placeholder or real name - check)",
    "BAD_ZIP": "ZIP is not 5 or 9 digits; athena drops the value",
    "BAD_DATE": "Not a valid MM/DD/YYYY date", "BAD_TIME": "Not a valid time", "BAD_INTEGER": "Not a whole number",
    "BAD_PHONE": "Phone is not 7 or 10 digits; athena drops the value", "BAD_STATE": "State is not 2 letters",
    "BAD_SEX": "Sex is not M / F / U", "BAD_NPI": "NPI fails the check digit", "TOO_LONG": "Longer than athena's maximum",
    "BAD_DATETIME": "Not a valid MM/DD/YYYY HH24:MI date and time", "FUTURE_DATE": "Document date is in the future",
    "BAD_CATEGORY": "Not one of athena's document categories", "BAD_LINK": "Not an s3:// link to a PDF / TIFF / BMP / PNG / "
    "JPG / GIF file", "LABEL_NOT_ALLOWED": "athena keeps no label for this category (moved to the internal note)",
}
FIX = {
    "Department": "Map each PM department to the athena department (crosswalk 'department')",
    "Provider Name": "Map each PM provider to the athena scheduling name or ID (crosswalk 'provider')",
    "Appointment Type": "Map each PM type (crosswalk 'appt_type'); blank type in PM = agree a default type",
    "Provider Group": "Client gives the athena provider group name; set once in the ETL",
    "Insurance Member ID": "Client decides: supply member IDs or leave these policies out",
    "DOB": "Client supplies DOB or excludes the patient", "Last Name": "Client supplies the name or excludes the patient",
    "First Name": "Client supplies the name or excludes the patient",
    "Primary Department": "Map to keep the value (row loads either way)", "Usual Provider": "Map to keep the value (row loads either way)",
}


def _sheet(wb, title, headers, rows, widths, num_cols=(), first=False):
    ws = wb.active if first else wb.create_sheet(title)
    ws.title = title
    for c, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=c, value=h)
        cell.fill, cell.font, cell.border = HDR, HFONT, BOX
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(c)].width = widths[c - 1]
    ws.row_dimensions[1].height = 32
    for i, row in enumerate(rows, 2):
        for c, v in enumerate(row, 1):
            cell = ws.cell(row=i, column=c, value=v)
            cell.font, cell.border = BODY, BOX
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if c in num_cols:
                cell.number_format = NUM
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"
    return ws


def write(report, folder: Path, specs: dict, out: Path) -> Path:
    from validate_load import SPEC_FILES
    wb = Workbook()

    # Summary - one row per file, totals by formula
    rows = []
    for name, f in report.files.items():
        blockers = sorted(((n, col, code) for (col, code), n in f.issues.items() if (col, code) in f.rejecting), reverse=True)
        main = "; ".join(f"{col}: {code} ({n:,})" for n, col, code in blockers[:3]) or (
            "No athena spec (agreed format) - cross-file checks only" if not f.has_spec else "None")
        rows.append([name.removesuffix(".csv"), f.rows, f.rows_rejected, None, main])
    ws = _sheet(wb, "Summary", ["athena file", "Rows", "Rows athena would REJECT", "Rows that load", "Main blockers (rows)"],
                rows, [26, 12, 16, 14, 90], (2, 3, 4), first=True)
    for i in range(2, len(rows) + 2):
        ws.cell(row=i, column=4, value=f"=B{i}-C{i}").number_format = NUM
        ws.cell(row=i, column=3).fill = RED if ws.cell(row=i, column=3).value else GREEN
    t = len(rows) + 2
    ws.cell(row=t, column=1, value="TOTAL").font = BOLD
    for c in (2, 3, 4):
        col = get_column_letter(c)
        cell = ws.cell(row=t, column=c, value=f"=SUM({col}2:{col}{t - 1})")
        cell.number_format, cell.font, cell.border = NUM, BOLD, BOX
    ws.cell(row=t + 2, column=1, value=f"Folder: {report.folder}. Checked against athena's import specifications. "
                                         "Counts only - no patient data.").font = Font(name=F, italic=True, size=9)

    # Issues - every (file, column, code) with REJECT / warning
    rows = []
    for name, f in report.files.items():
        spec = specs.get(SPEC_FILES.get(name, ""))
        for (col, code), n in sorted(f.issues.items(), key=lambda kv: -kv[1]):
            req = spec.columns[col].requirement if spec and col in spec.columns else None
            rows.append([name.removesuffix(".csv"), col, code, n, "REJECT" if (col, code) in f.rejecting else "Warning",
                         req or "-", MEANING.get(code, code), FIX.get(col, "Review with client") if (col, code) in f.rejecting
                         else FIX.get(col, "Optional clean-up")])
        for h in f.headers:
            rows.append([name.removesuffix(".csv"), "(header)", h, None, "REJECT", "-", "Header differs from the athena spec",
                         "Fix the ETL output layout"])
    ws = _sheet(wb, "Issues", ["File", "Column", "Issue", "Rows", "Effect", "athena rule", "Meaning", "Fix"],
                rows, [22, 24, 22, 11, 10, 20, 52, 52], (4,))
    for i in range(2, len(rows) + 2):
        ws.cell(row=i, column=5).fill = RED if ws.cell(row=i, column=5).value == "REJECT" else AMBER

    # Cross-file checks
    rows = [[k.removeprefix("REJECT "), v, "PASS" if v == 0 else "FAIL"] for k, v in report.cross.items()]
    ws = _sheet(wb, "Cross-file checks", ["Check", "Count", "Result"], rows, [80, 12, 10], (2,))
    for i in range(2, len(rows) + 2):
        ws.cell(row=i, column=3).fill = GREEN if ws.cell(row=i, column=3).value == "PASS" else RED

    # Provider draft files as sheets
    for fname, title in (("provider_load_DRAFT.csv", "Providers"), ("referringprovider_load_DRAFT.csv", "Referring Providers")):
        p = folder / fname
        if not p.exists():
            continue
        with p.open(newline="", encoding="utf-8") as fh:
            rd = csv.reader(fh)
            hdr = next(rd)
            body = [[int(v) if v.isdigit() and h not in ("NPI", "PM Provider ID") else v for h, v in zip(hdr, r)] for r in rd]
        ws = _sheet(wb, title, hdr, body, [14 if h != "Validation" else 44 for h in hdr],
                    tuple(i + 1 for i, h in enumerate(hdr) if h in ("Future Appointments", "Appointments (all)", "Encounters",
                                                                      "Patients (usual provider)")))
        vcol = hdr.index("Validation") + 1
        for i in range(2, len(body) + 2):
            v = ws.cell(row=i, column=vcol).value
            ws.cell(row=i, column=vcol).fill = GREEN if v == "OK" else (AMBER if str(v).startswith("RESOURCE") else RED)
        ws.cell(row=len(body) + 3, column=1,
                value="DRAFT: athena Provider / Referring Provider column spec not received yet - columns are ours and will be "
                      "remapped to athena's headers when the spec arrives.").font = BOLD

    # Client actions derived from the blocking issues
    acts = {}
    for name, f in report.files.items():
        for (col, code), n in f.issues.items():
            if (col, code) in f.rejecting:
                key = FIX.get(col, f"Resolve {col}: {code}")
                acts.setdefault(key, [0, set()])
                acts[key][0] += n
                acts[key][1].add(name.removesuffix(".csv"))
    prov_fix = sum(v for k, v in report.providers.items() if "not 'OK'" in k)
    rows = [[k, v[0], ", ".join(sorted(v[1])), "Open"] for k, v in sorted(acts.items(), key=lambda kv: -kv[1][0])]
    if prov_fix:
        rows.append(["Providers with future appointments missing a valid NPI / resource schedule", prov_fix, "providers", "Open"])
    _sheet(wb, "Client actions", ["Action", "Rows affected (may overlap)", "Files", "Status"], rows, [80, 16, 50, 10], (2,))

    wb.save(out)
    return out
