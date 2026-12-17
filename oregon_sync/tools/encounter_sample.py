"""Stage 3 review sample (user 12/15): about 100 encounters to check against athenaFlow - every note type, kind, year, age
group and text feature, and a spread of their combinations, from the encounter_report.csv of an encounter_build run.

    py -m oregon_sync.tools.encounter_sample --report <encounter_report.csv> --out <sample.csv> [--size 100]

Picks one encounter at a time: the one whose traits are least covered so far (a trait's first encounters weigh most, so a
rare type or year is never crowded out), at most MAX_PER_PATIENT per patient. Same report -> same sample.
Output is PHI (ids, dates): secure work folder only. Prints counts only."""
from __future__ import annotations

import argparse
import csv
import hashlib
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path

MAX_PER_PATIENT = 3
MAX_POINTERS = 8                        # ATTACHMENT notes: nothing to read in them but the attached file
AGE_GROUPS = ((18, "age 0-17"), (40, "age 18-39"), (65, "age 40-64"), (80, "age 65-79"), (999, "age 80+"))
TRAITS_COLUMN = "why_in_sample"


def _age_group(dob: str, date: str) -> str:
    """Age on the visit day; both dates start MM/DD/YYYY."""
    if len(dob) < 10:
        return "age unknown"
    age = int(date[6:10]) - int(dob[6:10]) - (date[:5] < dob[:5])
    return next(name for limit, name in AGE_GROUPS if age < limit)


def traits(row: Mapping[str, str]) -> tuple[str, ...]:
    """What this encounter exercises, single values and the combinations that matter for the layout of a note."""
    doc_type, year, kind = row["document_type"], row["date"][6:10], row["note_kind"]
    age = _age_group(row["dob"], row["date"])
    empty = row["empty_sections"].split() if kind == "SECTIONS" else []
    found = [f"type {doc_type}", f"year {year}", f"kind {kind}", age, f"sex {row['sex']}", f"department {row['department']}",
             f"{doc_type} / {kind}", f"{doc_type} / {year}", f"{age} / {year}", f"{doc_type} / {age}", f"{kind} / {age}"]
    found += [f"no {name}" for name in empty]
    if int(row["addenda"] or 0):
        found.append("has addendum")
    if int(row["unplaced_characters"] or 0):
        found.append("text before the first heading")
    return tuple(found)


def _tie_break(row: Mapping[str, str]) -> str:
    return hashlib.sha256(row["document_id"].encode()).hexdigest()


def pick(rows: Iterable[Mapping[str, str]], size: int) -> list[dict[str, str]]:
    """The sample, in pick order. A trait already in the sample n times is worth 1 / (n + 1)^2 to the next encounter."""
    pool = [(r, traits(r)) for r in sorted((r for r in rows if r["status"] == "JSON"), key=_tie_break)]
    seen: Counter[str] = Counter()
    per_patient: Counter[str] = Counter()
    picked: list[dict[str, str]] = []
    while len(picked) < size:
        pointers_full = sum(r["note_kind"] == "ATTACHMENT" for r in picked) >= MAX_POINTERS
        pool = [(r, t) for r, t in pool if per_patient[r["pm_id"]] < MAX_PER_PATIENT
                and not (pointers_full and r["note_kind"] == "ATTACHMENT")]
        if not pool:
            break
        best = max(range(len(pool)), key=lambda i: (sum((seen[t] + 1) ** -2 for t in pool[i][1]), -i))
        row, why = pool.pop(best)
        picked.append({**row, TRAITS_COLUMN: "; ".join(t for t in why if not seen[t])})
        seen.update(why)
        per_patient[row["pm_id"]] += 1
    return picked


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--report", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--size", type=int, default=100)
    a = ap.parse_args(argv)
    with a.report.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    sample = pick(rows, a.size)
    if not sample:
        print("STOPPED: no built encounter in the report", file=sys.stderr)
        return 1
    with a.out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, list(sample[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(sample)
    pool_traits = {t for r in rows if r["status"] == "JSON" for t in traits(r)}
    have = Counter(t for r in sample for t in traits(r))
    print(f"{len(sample)} encounters of {len({r['pm_id'] for r in sample})} patients from {len(rows)} notes -> {a.out}")
    for prefix in ("type ", "kind ", "age ", "sex ", "department ", "year "):
        print("  " + ", ".join(f"{t} {have[t]}" for t in sorted(pool_traits) if t.startswith(prefix) and " / " not in t))
    print("  " + ", ".join(f"{t} {n}" for t, n in sorted(have.items()) if t.startswith(("no ", "has ", "text "))))
    single = {t for t in pool_traits if " / " not in t}
    print(f"  traits covered: {len(single & set(have))} of {len(single)}; combinations: "
          f"{len(set(have) - single)} of {len(pool_traits - single)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
