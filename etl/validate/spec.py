"""athena import specification rules: header order + per-column requirement and max length, read from athena's
'<Name> Specifications.xlsx' files ('Headers - <Name>' sheet = exact header order, 'Header Details' = rules) and cached as
JSON (openpyxl needs ~25 s per workbook, so validation runs read the cache).

    python etl/validate/spec.py C:\\Users\\lovin\\Akhil\\Jobs\\Nimbus\\SpecFiles      (refresh etl/meta/athena_specs.json)"""
from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

CACHE = Path(__file__).resolve().parents[1] / "meta" / "athena_specs.json"
NAMES = ("Demographicsmatch", "Patientinsurance", "Appointment", "Clientrecordnumber", "Document")


@dataclass(frozen=True)
class Column:
    requirement: str | None          # Required | Conditionally Required | Recommended | None
    max_len: int | None


@dataclass(frozen=True)
class Spec:
    name: str
    headers: list[str]               # exact athena header order
    columns: dict[str, Column]


def read_xlsx(path: Path, name: str) -> Spec:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    header_rows = [r for r in wb[f"Headers - {name}"].iter_rows(values_only=True)]
    headers = [str(c).strip() for c in header_rows[-1] if c is not None]
    columns = {}
    for r in list(wb["Header Details"].iter_rows(values_only=True))[1:]:
        if not r or r[0] is None:
            continue
        req = str(r[1]).strip() if len(r) > 1 and r[1] else None
        mx = str(r[2]).strip() if len(r) > 2 and r[2] is not None else ""
        columns[str(r[0]).strip()] = Column(req if req in ("Required", "Conditionally Required", "Recommended") else None,
                                            int(mx) if mx.isdigit() else None)
    return Spec(name, headers, columns)


def build_cache(spec_dir: Path, out: Path = CACHE) -> dict[str, Spec]:
    specs = {n: read_xlsx(spec_dir / f"{n} Specifications.xlsx", n) for n in NAMES}
    out.write_text(json.dumps({n: {"headers": s.headers, "columns": {k: asdict(v) for k, v in s.columns.items()}}
                               for n, s in specs.items()}, indent=1), encoding="utf-8")
    return specs


def load_cache(path: Path = CACHE) -> dict[str, Spec]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {n: Spec(n, v["headers"], {k: Column(**c) for k, c in v["columns"].items()}) for n, v in raw.items()}


if __name__ == "__main__":
    built = build_cache(Path(sys.argv[1]))
    print({n: len(s.headers) for n, s in built.items()}, "->", CACHE)
