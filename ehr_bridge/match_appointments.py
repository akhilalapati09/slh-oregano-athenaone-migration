"""Are the practice's future appointments the same in PM and in the EHR?   READ-ONLY, run on ONA0067. Counts only.

Reads the future appointments of both databases, matches them in memory by PM PatientId + date + time and writes a report with
counts, provider names, book names and locations - no patient values, no appointment IDs, nothing is kept.
  EHR : ML.APPT of the patients with an ID in the space the extract uses (any practice: the EHR is shared). Provider and
        location come from the first appointment book, as in the vendor view ML.RPTAPPT.
  PM  : dbo.Appointments, kind 1, same rules as PM_E03 (canceled ones are read too, to tell 'canceled' from 'missing').
A book counts as the practice's when at least MIN_MATCHES of its appointments and MIN_SHARE of them match a PM appointment, so a
chance match does not make another practice's book ours. EHR appointments of our books that are NOT in PM are the ones to ask
the client about.

    py app\\match_appointments.py --config C:\\...\\agent_config.json        (PM server and database from the agent's config)
    py app\\match_appointments.py --pm-server HOST --pm-database NAME       (or given here; Windows login to PM)
Options: --since 2026-11-15 (count EHR rows created since), --out DIR (default: reports next to the package).
Needs python-tds (installed with the sync agent; else: py -m pip install --user python-tds==1.17.1)."""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clinical_extract as ce  # noqa: E402
import segment_test as st  # noqa: E402

MIN_MATCHES, MIN_SHARE = 3, 0.25
SCHEDULED, CANCELED = 0, 2                                   # ML.APPT.APPTSTATUS (0 scheduled, 1 no show, 2 canceled, 3 arrived)

EHR_SQL = """SELECT TRIM(e.EXTERNALID) AS pm_id, TO_CHAR(a.APPTDATE, 'YYYY-MM-DD') AS appt_day, a.APPTTIME, a.APPTSTATUS,
       a.EXTAPPTID, NVL(b.NAME, '<no book>') AS book, NVL(ul.NAME, NVL(bl.NAME, '<no location>')) AS home,
       CASE WHEN a.DB_CREATE_DATE >= TO_DATE('{since}', 'YYYY-MM-DD') THEN 1 ELSE 0 END AS created_since
  FROM ML.EXTID e
  JOIN ML.APPT a         ON a.PID = e.INTERNALID
  LEFT JOIN ML.BOOK b    ON b.ID = TO_NUMBER(REGEXP_SUBSTR(a.BOOKLIST, '-?[0-9]+'))
  LEFT JOIN ML.LOCREG bl ON bl.LOCID = b.LOCID
  LEFT JOIN ML.USR u     ON u.PVID = b.USERID
  LEFT JOIN ML.LOCREG ul ON ul.LOCID = u.HOMELOCATION
 WHERE e.EXTERNALSPACE = 1488220451000640 AND a.APPTDATE >= TRUNC(SYSDATE)"""

PM_SQL = """SELECT LTRIM(RTRIM(pp.PatientId)) AS pm_id, CONVERT(varchar(16), a.ApptStart, 120) AS appt_when, a.AppointmentsId,
       CASE WHEN ISNULL(a.Canceled, 0) <> 0 THEN 'CANCELED'
            WHEN ISNULL(st.Description, '') LIKE 'Obsolete%' OR ISNULL(pp.pstatus, 'A') = 'O'
              OR NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NULL OR NULLIF(LTRIM(RTRIM(pp.First)), '') IS NULL
              OR pp.Birthdate IS NULL THEN 'LEFT OUT' ELSE 'SCHEDULED' END AS state,
       ISNULL(prv.ListName, '<blank>') AS provider
  FROM dbo.Appointments a
  JOIN dbo.PatientProfile pp       ON pp.PatientProfileId  = a.OwnerId
  LEFT JOIN dbo.MedLists st        ON st.MedListsId        = pp.PatientStatusMId
  LEFT JOIN dbo.DoctorFacility prv ON prv.DoctorFacilityId = COALESCE(a.DoctorId, a.ResourceId)
 WHERE a.ApptKind = 1 AND a.ApptStart >= CAST(GETDATE() AS date)"""

EXACT_P, CANC_P, DAY_P, NONE_P = ("in EHR: same patient, date and time", "in EHR: but canceled there",
                                  "in EHR: same patient and date, other time", "NOT in the EHR")
EXACT_E, CANC_E, DAY_E, NONE_E = ("in PM: same patient, date and time", "in PM: but canceled there",
                                  "in PM: same patient and date, other time", "NOT in PM")


@dataclass(frozen=True)
class PmAppt:
    pid: str
    when: str
    appt_id: str
    state: str
    provider: str


@dataclass(frozen=True)
class EhrAppt:
    pid: str
    when: str
    status: int
    ext_id: str
    book: str
    home: str
    created_since: bool


@dataclass
class Result:
    pm_side: collections.Counter = field(default_factory=collections.Counter)
    ehr_side: collections.Counter = field(default_factory=collections.Counter)
    ext_id: collections.Counter = field(default_factory=collections.Counter)
    provider_book: collections.Counter = field(default_factory=collections.Counter)
    ehr_only_ours: dict = field(default_factory=dict)          # (book, home) -> [appointments, created since]
    ehr_only_other: dict = field(default_factory=dict)


def norm_id(v) -> str:
    return str(v or "").strip().upper()


def ehr_when(day: str, seconds) -> str:
    minutes = int(seconds or 0) // 60
    return f"{day} {minutes // 60:02d}:{minutes % 60:02d}"


def ext_id_outcome(ext_id: str, pm_id: str) -> str:
    ext = ext_id.strip()
    if not ext:
        return "blank"
    if ext == pm_id:
        return "equal to the PM appointment ID"
    return "ends with the PM appointment ID" if re.search(rf"(?<!\d){re.escape(pm_id)}$", ext) else "different"


def _pairs(pm_rows: list[PmAppt], ehr_rows: list[EhrAppt]) -> list[tuple[PmAppt, EhrAppt]]:
    """One-to-one matches on patient + date + time."""
    pool = collections.defaultdict(list)
    for e in ehr_rows:
        pool[e.pid, e.when].append(e)
    out = []
    for p in pm_rows:
        if pool.get((p.pid, p.when)):
            out.append((p, pool[p.pid, p.when].pop()))
    return out


def compare(pm_rows: list[PmAppt], ehr_rows: list[EhrAppt]) -> Result:
    r = Result()
    pm_sched = [p for p in pm_rows if p.state == "SCHEDULED"]
    ehr_sched = [e for e in ehr_rows if e.status == SCHEDULED]
    pairs = _pairs(pm_sched, ehr_sched)
    pm_done, ehr_done = {id(p) for p, _ in pairs}, {id(e) for _, e in pairs}
    for p, e in pairs:
        r.provider_book[p.provider, e.book] += 1
        r.ext_id[ext_id_outcome(e.ext_id, p.appt_id)] += 1

    ehr_canceled = {(e.pid, e.when) for e in ehr_rows if e.status == CANCELED}
    ehr_days = {(e.pid, e.when[:10]) for e in ehr_sched if id(e) not in ehr_done}
    for p in pm_sched:
        key = (p.pid, p.when)
        r.pm_side[EXACT_P if id(p) in pm_done else CANC_P if key in ehr_canceled else
                  DAY_P if (p.pid, p.when[:10]) in ehr_days else NONE_P] += 1

    pm_canceled = {(p.pid, p.when) for p in pm_rows if p.state == "CANCELED"}
    pm_days = {(p.pid, p.when[:10]) for p in pm_sched if id(p) not in pm_done}
    per_book = collections.Counter((e.book, e.home) for e in ehr_sched)
    matched = collections.Counter((e.book, e.home) for e in ehr_sched if id(e) in ehr_done)
    ours = {b for b, n in matched.items()
            if n / per_book[b] >= MIN_SHARE and (n >= MIN_MATCHES or per_book[b] < 2 * MIN_MATCHES)}
    for e in ehr_sched:
        key = (e.pid, e.when)
        outcome = (EXACT_E if id(e) in ehr_done else CANC_E if key in pm_canceled else
                   DAY_E if (e.pid, e.when[:10]) in pm_days else NONE_E)
        r.ehr_side[outcome] += 1
        if outcome == NONE_E:
            book = (e.book, e.home)
            row = (r.ehr_only_ours if book in ours else r.ehr_only_other).setdefault(book, [0, 0])
            row[0] += 1
            row[1] += int(e.created_since)
    return r


def _block(title: str, rows: list[str]) -> list[str]:
    return ["", f"== {title}"] + [f"  {x}" for x in rows or ["none"]]


def _books(d: dict) -> list[str]:
    rows = sorted(d.items(), key=lambda x: -x[1][0])
    return [f"{n:>6,}  created since {c:>6,}  {book} | {home}" for (book, home), (n, c) in rows]


def render(r: Result, pm_rows: list[PmAppt], ehr_rows: list[EhrAppt], since: str) -> str:
    states = collections.Counter(p.state for p in pm_rows)
    status = collections.Counter(e.status for e in ehr_rows)
    counts = lambda c: [f"{n:>6,}  {k}" for k, n in c.most_common()]                                           # noqa: E731
    total = lambda d: sum(v[0] for v in d.values())                                                            # noqa: E731
    out = [f"PM and EHR future appointments compared  {datetime.datetime.now():%Y-%m-%d %H:%M}",
           "Counts, provider, book and location names only - no patient values.",
           f"PM future (kind 1): {dict(states)}    EHR future, patients of our ID space, status: {dict(status)}",
           f"'created since' = EHR rows created on / after {since}"]
    out += _block("PM scheduled appointments (the file)", counts(r.pm_side))
    out += _block("EHR scheduled appointments", counts(r.ehr_side))
    out += _block("External ID of the exact matches", counts(r.ext_id))
    out += _block("PM provider -> EHR book (exact matches)", [f"{n:>6,}  {p} -> {b}" for (p, b), n in r.provider_book.most_common()])
    out += _block(f"IN OUR BOOKS BUT NOT IN PM: {total(r.ehr_only_ours):,} - ask the client", _books(r.ehr_only_ours))
    out += _block(f"In other books, not in PM: {total(r.ehr_only_other):,} - expected: other practices", _books(r.ehr_only_other))
    return "\n".join(out) + "\n"


def pm_settings(config: str | None, server: str | None, database: str | None, port: int) -> tuple[str, str, int]:
    if config:
        raw = json.loads(Path(config).read_text(encoding="utf-8-sig"))
        return raw["pm_server"], raw["pm_database"], int(raw.get("pm_port", port))
    if not (server and database):
        raise SystemExit("give --config (the agent's agent_config.json) or --pm-server and --pm-database")
    return server, database, port


def connect_pm(server: str, database: str, port: int):
    """Windows login, as the sync agent (its check passed on 2026-11-24). No name, no password."""
    import pytds
    import pytds.login
    return pytds.connect(auth=pytds.login.SspiAuth(server_name=server, port=port), dsn=server, database=database, port=port,
                         login_timeout=15, timeout=900, autocommit=True)


def read_pm(con) -> list[PmAppt]:
    cur = con.cursor()
    cur.execute("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED")            # reporting read; never blocks live PM users
    cur.execute(PM_SQL)
    return [PmAppt(norm_id(i), str(w), str(a), str(s), str(p)) for i, w, a, s, p in cur.fetchall()]


def read_ehr(db, since: str) -> list[EhrAppt]:
    _, rows = db.fetch(EHR_SQL.format(since=since), None)
    return [EhrAppt(norm_id(i), ehr_when(d, t), int(s if s is not None else -1), str(x or ""), str(b), str(h), bool(c))
            for i, d, t, s, x, b, h, c in rows]


def main(argv: list[str] | None = None, ehr=None, pm=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="the sync agent's agent_config.json (PM server, database, port)")
    ap.add_argument("--pm-server")
    ap.add_argument("--pm-database")
    ap.add_argument("--pm-port", type=int, default=1433)
    ap.add_argument("--since", default="2026-11-15", type=lambda v: f"{datetime.date.fromisoformat(v)}")
    ap.add_argument("--out", default=str(st.PACK.parent / "reports"))
    a = ap.parse_args(argv)
    server, database, port = pm_settings(a.config, a.pm_server, a.pm_database, a.pm_port)
    step = "PM"
    try:
        if pm is None:
            try:
                pm = connect_pm(server, database, port)
            except ImportError:
                print("python-tds is missing: py -m pip install --user python-tds==1.17.1")
                return 2
        print("Reading PM appointments ...")
        pm_rows = read_pm(pm)
        pm.close()
        step = "EHR"
        if ehr is None:
            if not st.require_oracledb():
                return 2
            ehr = ce.Db(st.ask_password(False, f"Password for {st.DB_USER} (not shown, not saved): "))
        print("Reading EHR appointments ...")
        try:
            ehr_rows = read_ehr(ehr, a.since)
        finally:
            ehr.close()
    except Exception as e:  # noqa: BLE001 - a driver message can quote a data value: only the class is shown
        print(f"[ERROR] {step} read failed: {type(e).__name__}")
        return 2
    text = render(compare(pm_rows, ehr_rows), pm_rows, ehr_rows, a.since)
    folder = Path(a.out)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"appointment_match_{datetime.datetime.now():%Y%m%d_%H%M%S}.txt"
    path.write_text(text, encoding="utf-8")
    print(text + f"Report (counts only, safe to share): {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
