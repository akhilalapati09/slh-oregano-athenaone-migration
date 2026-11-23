"""Regression: new ETL output (out.*) vs the first version (sql/oregon_migration_queries/1_pm_extract PM_E01-E03), compared ON THE BOX field by field.
Prints counts only (rows, keys missing on either side, differing values per column) - never data values.
   python etl/tests/regression_vs_v1.py oregano
Expected differences (deliberate, see etl/RULES.md): State / Zip in Demographicsmatch and Appointment."""
from __future__ import annotations

import base64
import sys
from pathlib import Path

ETL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ETL))
import run_etl  # noqa: E402

PAIRS = [  # (name, old query, new view, key column numbers (1-based) or None = whole-row multiset compare)
    ("Demographicsmatch", "PM_E01_demographicsmatch.sql", "out.demographicsmatch", [91]),
    ("Patientinsurance", "PM_E02_patientinsurance.sql", "out.patientinsurance", [17, 19]),
    ("Appointment", "PM_E03_appointments_future.sql", "out.appointment", None),
]
COMPARE = r'''
import sys, collections
def load(p):
    rows = []
    for line in open(p, encoding="utf-8", errors="replace"):
        line = line.rstrip("\n")
        if not line:
            continue
        rows.append(["" if v in ("NULL",) else v.strip() for v in line.split("\x1f")])
    return rows
old, new = load(sys.argv[1]), load(sys.argv[2])
if old:  # columns the ETL adds after the v1 layout (Demographicsmatch pair 2 = Legacy EHR ID) have no v1 counterpart
    new = [r[:len(old[0])] for r in new]
keys = [int(k) - 1 for k in sys.argv[3].split(",")] if sys.argv[3] != "-" else None
width = collections.Counter(len(r) for r in old + new).most_common(1)[0][0]
bad_old, bad_new = sum(len(r) != width for r in old), sum(len(r) != width for r in new)
old, new = [r for r in old if len(r) == width], [r for r in new if len(r) == width]
print(f"lines with the wrong column count (a line break inside a value): old={bad_old} new={bad_new}")
print(f"rows old={len(old)} new={len(new)} cols={width}")
if keys is None:
    a, b = collections.Counter(map(tuple, old)), collections.Counter(map(tuple, new))
    print(f"identical rows={sum((a & b).values())} only_old={sum((a - b).values())} only_new={sum((b - a).values())}")
    # per-column: compare rows sorted the same way (patient key + date + time)
    old.sort(); new.sort()
    pairs = list(zip(old, new))
else:
    o = {tuple(r[k] for k in keys): r for r in old}
    n = {tuple(r[k] for k in keys): r for r in new}
    print(f"keys only_old={len(o.keys() - n.keys())} only_new={len(n.keys() - o.keys())} duplicate_keys old={len(old) - len(o)} new={len(new) - len(n)}")
    pairs = [(o[k], n[k]) for k in o.keys() & n.keys()]
diff = collections.Counter()
for a, b in pairs:
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            diff[i + 1] += 1
for col, cnt in sorted(diff.items()):
    print(f"col {col}: {cnt} differing values")
if not diff:
    print("all compared values identical")
'''


def main(client: str) -> None:
    r = run_etl.Runner(client, "2026-01-01", False)
    cfg = r.cfg
    cmp_b64 = base64.b64encode(COMPARE.encode()).decode()
    for name, old_sql, view, keys in PAIRS:
        old_body = (ETL.parent / "sql" / "oregon_migration_queries" / "1_pm_extract" / old_sql).read_text(encoding="utf-8-sig")
        new_body = f"SET NOCOUNT ON; SELECT * FROM {view};"
        q_old = base64.b64encode(old_body.encode()).decode()
        q_new = base64.b64encode(new_body.encode()).decode()
        sep = '"$(printf \'\\037\')"'
        script = (
            "D=$(mktemp -d); trap 'rm -rf \"$D\"' EXIT; "
            f"echo {q_old} | base64 -d > $D/old.sql; echo {q_new} | base64 -d > $D/new.sql; echo {cmp_b64} | base64 -d > $D/cmp.py; "
            + run_etl.mm.SA_ENV + "; "
            f"{run_etl.SQLCMD} -d {cfg['src_db']} -i $D/old.sql -h -1 -W -s {sep} -f o:65001 -o $D/old.txt && "
            f"{run_etl.SQLCMD} -d {cfg['work_db']} -i $D/new.sql -h -1 -W -s {sep} -f o:65001 -o $D/new.txt; "
            "unset SQLCMDPASSWORD; "
            f"python3 $D/cmp.py $D/old.txt $D/new.txt {','.join(map(str, keys)) if keys else '-'}")
        out, err = r.aws.run(r.iid, script, 900, f"etl regression {name}")
        print(f"== {name}\n{run_etl.scrub(out + err)}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "oregano")
