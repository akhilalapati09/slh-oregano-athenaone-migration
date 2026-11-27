"""Can this Windows account READ the document files athenaFlow points at?  READ-ONLY, run on ONA0067.

Takes a random sample of file references of PM-linked patients (ML.EXTREFERENCES), and for each one that sits under a share
in SHARES checks that the file exists, is not empty and starts with the signature of its type. Only the first 8 bytes are
read and nothing is copied, kept or shown. The report has share names, years, outcomes and sizes only - no file names, no
paths, no patient values - so it can be sent back.

    py app\\file_access_test.py                        (100 files per share; asks for the database password)
    py app\\file_access_test.py --per-share 300        (more files)      --out DIR  (default: reports next to the package)

Outcomes: OK | MISSING | DENIED | EMPTY | WRONG_TYPE (content is not what the extension says) | TIMEOUT | OS_ERROR_<code>
          NOT_TESTED = the share timed out 3 times in a row, the rest was skipped.
Safety: a file is opened only when its reference is under a share listed in SHARES (never another host, never '..')."""
from __future__ import annotations

import argparse
import collections
import datetime
import os
import random
import re
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clinical_extract as ce  # noqa: E402
import segment_test as st  # noqa: E402

BS = chr(92)
DOMAIN = ".nsc.local"
SHARES = tuple(BS * 2 + "nscims01" + BS + s for s in ("READDOCS1$", "READDOCS$", "NSCPHREESIA", "PC"))
MAX_TIMEOUTS = 3
SIGNATURES = {"pdf": (b"%PDF",), "tif": (b"II*\x00", b"MM\x00*"), "tiff": (b"II*\x00", b"MM\x00*"), "jpg": (b"\xff\xd8",),
              "jpeg": (b"\xff\xd8",), "png": (b"\x89PNG",), "bmp": (b"BM",), "rtf": (b"{\\rtf",)}

# About 1% of the references, picked by hash (no sort of the whole table). Oracle 11g syntax, no bind variables.
SAMPLE_SQL = """WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID
                              WHERE EXTERNALSPACE = 1488220451000640)
SELECT TRIM(x.MONIKER) AS ref, TO_CHAR(d.DB_CREATE_DATE, 'YYYY') AS yr
  FROM ML.EXTREFERENCES x
  JOIN ML.DOCUMENT d ON d.SDID = x.DOCID
  JOIN pats p ON p.pid = d.PID
 WHERE ORA_HASH(x.EXTREFID, 99) = 7 AND SUBSTR(TRIM(x.MONIKER), 1, 2) = CHR(92) || CHR(92)"""


@dataclass
class ShareResult:
    outcomes: collections.Counter = field(default_factory=collections.Counter)
    by_period: dict = field(default_factory=lambda: collections.defaultdict(collections.Counter))
    bytes_ok: int = 0


def share_of(ref: str | None, shares: tuple[str, ...]) -> str | None:
    """The listed share this reference is a file of, or None (= must not be opened)."""
    if not ref or not ref.startswith(BS * 2):
        return None
    parts = ref[2:].replace("/", BS).split(BS)
    if len(parts) < 3 or any(p.strip(" .") == "" for p in parts) or any(":" in p for p in parts):
        return None                                  # no file part, an empty / '.' / '..' part, or an alternate data stream
    host = parts[0].lower().removesuffix(DOMAIN)
    return next((s for s in shares if s.lower() == (BS * 2 + host + BS + parts[1]).lower()), None)


def signature_ok(head: bytes, ext: str) -> bool | None:
    """True / False when the type is known, None when there is no signature to compare with."""
    sigs = SIGNATURES.get(ext)
    return None if sigs is None else any(head.startswith(s) for s in sigs)


def _probe(path: str) -> tuple[str, int]:
    size = os.stat(path).st_size
    if size == 0:
        return "EMPTY", 0
    with open(path, "rb") as fh:
        head = fh.read(8)
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    return ("WRONG_TYPE" if signature_ok(head, ext) is False else "OK"), size


def check_file(path: str, timeout_s: float) -> tuple[str, int]:
    """(outcome, size). Runs in a daemon thread so a hung share cannot hang the test; error text is never kept (has paths)."""
    result: list[tuple[str, int]] = []

    def work():
        try:
            result.append(_probe(path))
        except FileNotFoundError:
            result.append(("MISSING", 0))
        except PermissionError:
            result.append(("DENIED", 0))
        except OSError as e:
            result.append((f"OS_ERROR_{getattr(e, 'winerror', None) or e.errno}", 0))

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout_s)
    return result[0] if result else ("TIMEOUT", 0)


def period(year: int | None) -> str:
    if not year:
        return "unknown year"
    return "2007-2014" if year <= 2014 else "2015-2020" if year <= 2020 else "2021-now"


def run_share(refs: list[tuple[str, int | None]], timeout_s: float) -> ShareResult:
    res, timeouts = ShareResult(), 0
    for i, (path, year) in enumerate(refs):
        outcome, size = check_file(path, timeout_s)
        res.outcomes[outcome] += 1
        res.by_period[period(year)][outcome] += 1
        res.bytes_ok += size if outcome == "OK" else 0
        timeouts = timeouts + 1 if outcome == "TIMEOUT" else 0
        if timeouts == MAX_TIMEOUTS and i + 1 < len(refs):
            res.outcomes["NOT_TESTED"] += len(refs) - i - 1
            break
    return res


def counts(c: collections.Counter) -> str:
    return ", ".join(f"{k} {n}" for k, n in c.most_common())


def render(results: dict[str, ShareResult], sampled: int, outside: int) -> str:
    out = [f"athenaFlow file access test  {datetime.datetime.now():%Y-%m-%d %H:%M}",
           "Counts only - no file names, paths or patient values.",
           f"Sampled network references: {sampled:,}; not under a listed share (not opened): {outside:,}", ""]
    for share, r in results.items():
        tested = sum(n for k, n in r.outcomes.items() if k != "NOT_TESTED")
        if not tested:
            out.append(f"{share}: no references in the sample")
            continue
        ok = r.outcomes["OK"]
        avg = f", average size {r.bytes_ok / ok / 1024:,.0f} KB" if ok else ""
        out.append(f"{share}: tested {tested}, readable {100 * ok / tested:.0f}%{avg}")
        out.append(f"    {counts(r.outcomes)}")
        out += [f"    {p}: {counts(c)}" for p, c in sorted(r.by_period.items())]
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None, db=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--per-share", type=int, default=100, help="files tested per share (default 100)")
    ap.add_argument("--timeout", type=float, default=20, help="seconds allowed per file (default 20)")
    ap.add_argument("--out", default=str(st.PACK.parent / "reports"))
    a = ap.parse_args(argv)
    if db is None:
        if not st.require_oracledb():
            return 2
        db = ce.Db(st.ask_password(False, f"Password for {st.DB_USER} (not shown, not saved): "))
    print("Picking a random sample of file references (a few minutes) ...")
    try:
        _, rows = db.fetch(SAMPLE_SQL, None)
    except ce.ExtractError as e:
        print(f"[ERROR] {e}")
        return 2
    finally:
        db.close()
    picked: dict[str, list] = {s: [] for s in SHARES}
    outside = 0
    for ref, yr in rows:
        share = share_of(ref, SHARES)
        if share is None:
            outside += 1
        else:
            picked[share].append((ref, int(yr) if re.fullmatch(r"\d{4}", yr or "") else None))
    results = {}
    for share, refs in picked.items():
        print(f"Testing {share} ...")
        results[share] = run_share(random.sample(refs, min(a.per_share, len(refs))), a.timeout)
    text = render(results, len(rows), outside)
    folder = Path(a.out)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"file_access_{datetime.datetime.now():%Y%m%d_%H%M%S}.txt"
    path.write_text(text, encoding="utf-8")
    print(text + f"Report (counts only, safe to share): {path}")
    return 0 if any(r.outcomes["OK"] for r in results.values()) else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)                                   # a thread still waiting on a dead share must not keep the process open
