"""Parses the athenaFlow 25.0 data dictionary (HTML export) into CSVs for schema analysis:
   tables.csv (table, description), columns.csv (table, column, type, mandatory, description),
   fks.csv (child, parent, fk_name - declared), joins.csv (child, column, parent, parent_column, source - declared + inferred
   from column descriptions).   python etl/meta/parse_emr_dictionary.py"""
import csv
import html
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "athenaFlow 25.0_DataDictionary (2)" / "athenaFlow 25.0_files"
OUT = Path(__file__).resolve().parent / "emr_dictionary"


def text(f: Path) -> str:
    t = f.read_text(encoding="utf-8", errors="ignore")
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(t)).replace("athenaFlow 25.0", "", 1).strip()


tables, columns, fks = {}, [], []
for f in sorted(SRC.glob("*.htm")):
    t = text(f)
    if m := re.match(r"Table (\w+) \1 (?:table description (.*?) \1 )?SQL DDL", t):
        tables[m[1].upper()] = (m[2] or "").strip()
    elif m := re.match(r"Table (\w+): column (\w+) (?:Column description (.*?) )?Data type Data Type (\S+(?: \S+)?) Mandatory (\w+)", t):
        columns.append((m[1].upper(), m[2].upper(), m[4], m[5], (m[3] or "").strip()))
    elif t.startswith("List of references Child Table Parent Table Name"):
        body = t.split("Name", 1)[1].split(" Previous ")[0].split(" Home ")[0]
        toks = body.split()
        for i in range(0, len(toks) - 2, 3):
            fks.append((toks[i].upper(), toks[i + 1].upper(), toks[i + 2]))

# per-reference pages give the join columns of declared FKs: "Reference X Parent child information Name X ... Parent column / Child column"
fkcols = []
for f in sorted(SRC.glob("*.htm")):
    t = text(f)
    if t.startswith("Reference ") and (j := re.search(r"alter table ML\.(\w+) add constraint (\w+) foreign key \(([^)]*)\) "
                                                      r"references ML\.(\w+) \(([^)]*)\)", t)):
        fkcols.append(j.groups())

cols_by_table = {}
for tb, c, *_ in columns:
    cols_by_table.setdefault(tb, set()).add(c)
known = set(tables) | set(cols_by_table)
joins = set()
for child, name, ccols, parent, pcols in fkcols:
    for cc, pc in zip(ccols.split(","), pcols.split(",")):
        joins.add((child.upper(), cc.strip().upper(), parent.upper(), pc.strip().upper(), "declared FK " + name))
pat = [  # phrasing used in the column descriptions
    re.compile(r"\b(?:the |a )?(\w+) (?:column )?(?:in|of|from) the (\w+) table", re.I),
    re.compile(r"\breferences? (?:to )?(?:the )?(\w+)\.(\w+)", re.I),
    re.compile(r"\b(\w+)\.(\w+)\b"),
]
for tb, c, typ, mand, desc in columns:
    for p in pat:
        for a, b in p.findall(desc):
            pc, pt = (a, b) if p is pat[0] else (b, a)
            pt, pc = pt.upper(), pc.upper()
            if pt in known and pc in cols_by_table.get(pt, ()) and pt != tb:
                joins.add((tb, c, pt, pc, "description"))

OUT.mkdir(exist_ok=True)
def write(name, header, rows):
    with (OUT / name).open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh); w.writerow(header); w.writerows(sorted(rows))
write("tables.csv", ["table", "description"], tables.items())
write("columns.csv", ["table", "column", "type", "mandatory", "description"], columns)
write("fks.csv", ["child", "parent", "fk_name"], set(fks))
write("joins.csv", ["child", "child_column", "parent", "parent_column", "source"], joins)
print(f"tables={len(tables)} columns={len(columns)} fks={len(set(fks))} fk_pages={len(fkcols)} joins={len(joins)}")
