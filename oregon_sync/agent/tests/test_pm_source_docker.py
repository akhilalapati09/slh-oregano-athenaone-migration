"""Integration tests for oregon_sync/agent/sources/pm.py against a local SQL Server 2022 container (never a real PM server).
Builds stub tables shaped like athenaPractice (primary keys and patient links as in the 25.0 data dictionary) with
synthetic rows in a throwaway database, which is dropped afterwards. Skipped unless python-tds is installed and the
OREGON_SYNC_TEST_MSSQL_* variables point at the container.
   docker run -d -p 14330:1433 -e ACCEPT_EULA=Y -e MSSQL_SA_PASSWORD=<pw> mcr.microsoft.com/mssql/server:2022-latest
   set OREGON_SYNC_TEST_MSSQL_HOST=localhost & set OREGON_SYNC_TEST_MSSQL_PORT=14330
   set OREGON_SYNC_TEST_MSSQL_USER=sa & set OREGON_SYNC_TEST_MSSQL_PASSWORD=<pw>
   py -m pytest oregon_sync/agent -q -m docker"""
from __future__ import annotations

import csv
import gzip
import os
import secrets
import uuid

import pytest

from oregon_sync.agent.sources import pm
from oregon_sync.agent.sources.pm import PmSource

pytestmark = pytest.mark.docker

ENV = {k: os.environ.get(f"OREGON_SYNC_TEST_MSSQL_{k}") for k in ("HOST", "PORT", "USER", "PASSWORD")}
if not all(ENV.values()):
    pytest.skip("OREGON_SYNC_TEST_MSSQL_HOST/PORT/USER/PASSWORD not set", allow_module_level=True)
try:
    import pytds
except ModuleNotFoundError:
    pytest.skip("python-tds (pytds) not installed", allow_module_level=True)

AUDIT = "Created datetime NOT NULL DEFAULT '2026-01-01', LastModified datetime NOT NULL DEFAULT '2026-01-01'"
DDL = {
    "MedLists": "MedListsId int PRIMARY KEY, TableName varchar(30), Description varchar(255)",
    "PatientProfile": "PatientProfileId int PRIMARY KEY, PatientId varchar(20), PatientStatusMId int, pstatus varchar(2), "
                      "First varchar(35), Last varchar(60), Birthdate datetime, GuarantorId int, EmployerId int",
    "PatientRace": "PatientRaceId int PRIMARY KEY, PatientProfileId int NOT NULL, PatientRaceMid int",
    "PatientEthnicity": "PatientEthnicityId numeric(19, 0) PRIMARY KEY, PatientProfileId int NOT NULL, "
                        "PatientEthnicityMid int",
    "Guarantor": "GuarantorId int PRIMARY KEY, PatientProfileId int, Last varchar(60), EmployerId int",
    "Employer": "EmployerId int PRIMARY KEY, Name varchar(60)",
    "PatientContacts": "PatientContactsId int PRIMARY KEY, Last varchar(60), First varchar(35)",
    "PatientRelationship": "PatientRelationshipId numeric(19, 0) PRIMARY KEY, PatientProfileId int NOT NULL, "
                           "Type smallint NOT NULL, RelatedPartyId int",
    "PatientInsurance": "PatientInsuranceId int PRIMARY KEY, PatientProfileId int NOT NULL, InsuredId varchar(30), "
                        "Inactive bit NOT NULL",
    "Appointments": "AppointmentsId int PRIMARY KEY, ApptKind int, OwnerId int, ApptStart datetime, Notes text",
    "PatientVisit": "PatientVisitId int PRIMARY KEY, PatientProfileId int NOT NULL, Visit datetime",
    "PatientVisitDiags": "PatientVisitDiagsId int PRIMARY KEY, PatientVisitId int NOT NULL, Code varchar(10)",
    "PatientVisitProcs": "PatientVisitProcsId int PRIMARY KEY, PatientVisitId int NOT NULL, CPTCode varchar(10), "
                         "TotalFee money, Units float, Voided bit, Stamp varbinary(16), DateOfServiceFrom datetime",
    "DoctorFacility": "DoctorFacilityId int PRIMARY KEY, ListName varchar(60)",
    "InsuranceCarriers": "InsuranceCarriersId int PRIMARY KEY, Name varchar(60)",
    "ApptType": "ApptTypeId int PRIMARY KEY, Name varchar(60)",
    "Language": "LanguageId int PRIMARY KEY, ShortDescription varchar(60)",
}
# Patients 1001/1002 active (one family: shared guarantor 501), 1003 status 'Obsolete', 1004 pstatus 'O'.
ROWS = [
    "INSERT MedLists VALUES (1, 'PatientProfileStatus', 'Active'), (2, 'PatientProfileStatus', 'Obsolete - duplicate')",
    "INSERT PatientProfile (PatientProfileId, PatientId, PatientStatusMId, pstatus, First, Last, Birthdate, GuarantorId, "
    "EmployerId) VALUES (1001, 'T1001', 1, 'A', 'ANN', 'TESTPATIENT', '1970-01-15', 501, 601), "
    "(1002, 'T1002', NULL, NULL, 'BEN', 'TESTPATIENT', '1970-01-15', 501, NULL), "
    "(1003, 'T1003', 2, 'A', 'CAT', 'TESTPATIENT', '1970-01-15', 503, 603), "
    "(1004, 'T1004', 1, 'O', 'DAN', 'TESTPATIENT', '1970-01-15', NULL, NULL)",
    "INSERT PatientRace (PatientRaceId, PatientProfileId, PatientRaceMid) VALUES (1, 1001, 1), (2, 1002, 1), (3, 1003, 1)",
    "INSERT PatientEthnicity (PatientEthnicityId, PatientProfileId, PatientEthnicityMid) VALUES (1, 1001, 1), (2, 1002, 1), "
    "(3, 1003, 1)",
    "INSERT Guarantor (GuarantorId, PatientProfileId, Last, EmployerId) VALUES (501, 1001, 'TESTPATIENT', 602), "
    "(503, 1003, 'TESTPATIENT', NULL)",
    "INSERT Employer (EmployerId, Name) VALUES (601, 'TEST EMPLOYER A'), (602, 'TEST EMPLOYER B'), (603, 'TEST EMPLOYER C')",
    "INSERT PatientContacts (PatientContactsId, Last, First) VALUES (701, 'TESTCONTACT', 'A'), (702, 'TESTCONTACT', 'B')",
    "INSERT PatientRelationship (PatientRelationshipId, PatientProfileId, Type, RelatedPartyId) VALUES "
    "(1, 1001, 5, 701), (2, 1002, 5, 701), (3, 1001, 1, 702), (4, 1003, 5, 702)",
    "INSERT PatientInsurance (PatientInsuranceId, PatientProfileId, InsuredId, Inactive) VALUES "
    "(1, 1001, 'TESTMEMBER1', 0), (2, 1003, 'TESTMEMBER3', 1)",
    "INSERT Appointments (AppointmentsId, ApptKind, OwnerId, ApptStart, Notes) VALUES "
    "(1, 1, 1001, '2026-02-01 09:00', 'synthetic'), (2, 2, 1001, '2026-02-01 10:00', NULL), (3, 1, 1003, NULL, NULL)",
    "INSERT PatientVisit (PatientVisitId, PatientProfileId, Visit) VALUES (11, 1001, '2026-02-01'), (12, 1002, NULL), "
    "(13, 1003, NULL)",
    "INSERT PatientVisitDiags (PatientVisitDiagsId, PatientVisitId, Code) VALUES (1, 11, 'Z00.00'), (2, 13, 'Z00.01')",
    "INSERT PatientVisitProcs (PatientVisitProcsId, PatientVisitId, CPTCode, TotalFee, Units, Voided, Stamp, "
    "DateOfServiceFrom) VALUES (1, 11, '99213', 120.50, 1, 0, 0x00FF, '2026-02-01'), (2, 12, '99214', 0, 2.5, 1, NULL, NULL), "
    "(3, 13, '99215', 10, 1, 0, NULL, NULL)",
    "INSERT DoctorFacility VALUES (1, 'TEST DOCTOR')",
    "INSERT InsuranceCarriers VALUES (1, 'TEST CARRIER')",
    "INSERT ApptType VALUES (1, 'TEST TYPE')",
    "INSERT Language VALUES (1, 'English')",
]


def _connect(database: str, user: str | None = None, password: str | None = None):
    return pytds.connect(dsn=ENV["HOST"], port=int(ENV["PORT"]), database=database, user=user or ENV["USER"],
                         password=password or ENV["PASSWORD"], login_timeout=pm.LOGIN_TIMEOUT_S,
                         timeout=pm.QUERY_TIMEOUT_S, autocommit=True)


def _admin(database: str, *statements: str) -> None:
    with _connect(database) as conn, conn.cursor() as cur:
        for sql in statements:
            cur.execute(sql)


@pytest.fixture(scope="module")
def db():
    name = f"oregon_sync_test_{uuid.uuid4().hex[:12]}"
    _admin("master", f"CREATE DATABASE [{name}]")
    try:
        _admin(name, *(f"CREATE TABLE dbo.[{t}] ({cols}, {AUDIT})" for t, cols in DDL.items()), *ROWS)
        yield name
    finally:
        _admin("master", f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE", f"DROP DATABASE [{name}]")


@pytest.fixture
def source(db):
    return PmSource(lambda: _connect(db))


def _read(path) -> list[dict[str, str]]:
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _snapshot(source, out) -> dict[str, dict[tuple[str, str], str]]:
    source.snapshot(out)
    return {t: {(r["pk"], r["patient_profile_id"]): r["row_hash"] for r in _read(out / f"{t}.snapshot.csv.gz")}
            for t in pm.PM_TABLES}


def test_extract_returns_only_given_patients(source, tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "IDS_PER_STATEMENT", 1)  # 1001 and 1002 in separate statements: shared rows written once
    counts = source.extract([1001, 1002], tmp_path)
    ids = {t: sorted(r[pm.PRIMARY_KEY[t]] for r in _read(tmp_path / f"{t}.csv.gz")) for t in pm.PM_TABLES}
    assert ids == {
        "PatientProfile": ["1001", "1002"], "PatientRace": ["1", "2"], "PatientEthnicity": ["1", "2"],
        "Guarantor": ["501"], "Employer": ["601", "602"],
        "PatientContacts": ["701"], "PatientRelationship": ["1", "2", "3"], "PatientInsurance": ["1"],
        "Appointments": ["1"], "PatientVisit": ["11", "12"], "PatientVisitDiags": ["1"], "PatientVisitProcs": ["1", "2"],
    }
    assert counts == {t: len(v) for t, v in ids.items()}
    proc = _read(tmp_path / "PatientVisitProcs.csv.gz")[0]
    assert list(proc) == ["PatientVisitProcsId", "PatientVisitId", "CPTCode", "TotalFee", "Units", "Voided", "Stamp",
                          "DateOfServiceFrom", "Created", "LastModified"]
    assert (proc["TotalFee"], proc["Stamp"], proc["Voided"], proc["DateOfServiceFrom"]) == (
        "120.5000", "00ff", "0", "2026-02-01T00:00:00")
    second = _read(tmp_path / "PatientVisitProcs.csv.gz")[1]  # SQL NULL is the sentinel \N, never an empty field
    assert (second["Stamp"], second["DateOfServiceFrom"]) == (pm.NULL_TEXT, pm.NULL_TEXT) == (r"\N", r"\N")


def test_obsolete_patient_listed_with_flag(source):
    refs = {r.patient_profile_id: r for r in source.list_patients()}
    assert sorted(refs) == [1001, 1002, 1003, 1004]
    assert {i: r.included for i, r in refs.items()} == {1001: True, 1002: True, 1003: False, 1004: False}
    assert refs[1003].patient_id == "T1003"


def test_extract_reference_ships_whole_tables(source, tmp_path):
    counts = source.extract_reference(tmp_path)
    assert {t: n for t, n in counts.items() if t != "_columns"} == {t: (2 if t == "MedLists" else 1) for t in pm.PM_REFERENCE}
    columns = _read(tmp_path / "_columns.csv.gz")
    assert counts["_columns"] == len(columns) and {r["TABLE_NAME"] for r in columns} == set(pm.COLUMNS_TABLES)
    procs = [r for r in columns if r["TABLE_NAME"] == "PatientVisitProcs"]
    assert [(r["COLUMN_NAME"], r["DATA_TYPE"]) for r in procs][:4] == [
        ("PatientVisitProcsId", "int"), ("PatientVisitId", "int"), ("CPTCode", "varchar"), ("TotalFee", "money")]
    assert procs[2]["CHARACTER_MAXIMUM_LENGTH"] == "10" and procs[6]["DATA_TYPE"] == "varbinary"
    assert procs[0]["CHARACTER_MAXIMUM_LENGTH"] == r"\N"  # NULL for an int column


def test_snapshot_hash_changes_when_any_column_changes(source, db, tmp_path):
    before = _snapshot(source, tmp_path / "s0")
    assert list(before["Guarantor"]) == [("501", "1001"), ("501", "1002"), ("503", "1003")]
    edits = ["CPTCode = '99999'", "TotalFee = 120.51", "Units = 1.5", "Voided = 1", "Stamp = 0x00FE",
             "DateOfServiceFrom = '2026-02-02'", "LastModified = '2026-03-01'", "CPTCode = NULL"]
    for n, edit in enumerate(edits, start=1):
        _admin(db, f"UPDATE dbo.PatientVisitProcs SET {edit} WHERE PatientVisitProcsId = 1")
        after = _snapshot(source, tmp_path / f"s{n}")
        changed = [k for t in pm.PM_TABLES for k, h in after[t].items() if before[t][k] != h]
        assert changed == [("1", "1001")], edit
        before = after


def test_write_permission_detected_for_owner_login(source):
    with pytest.raises(PermissionError, match="^PM_WRITE_PERMISSION$"):
        source.assert_read_only()


def test_read_only_login_passes_until_one_table_grant(db):
    login, password = f"oregon_ro_{uuid.uuid4().hex[:8]}", secrets.token_urlsafe(18) + "aA1!"
    _admin("master", f"CREATE LOGIN [{login}] WITH PASSWORD = '{password}', CHECK_POLICY = OFF")
    try:
        _admin(db, f"CREATE USER [{login}] FOR LOGIN [{login}]", f"ALTER ROLE db_datareader ADD MEMBER [{login}]")
        reader = PmSource(lambda: _connect(db, login, password))
        reader.assert_read_only()
        _admin(db, f"GRANT INSERT ON dbo.PatientRace TO [{login}]")
        with pytest.raises(PermissionError, match="^PM_WRITE_PERMISSION$"):
            reader.assert_read_only()
    finally:
        _admin(db, f"IF USER_ID('{login}') IS NOT NULL DROP USER [{login}]")
        _admin("master", f"DROP LOGIN [{login}]")
