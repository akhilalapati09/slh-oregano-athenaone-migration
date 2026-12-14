"""A small, deterministic synthetic source for the end-to-end test and the synthetic dry run: PM rows (athenaPractice shape,
SQL Server), EHR rows (athenaFlow schema ML, Oracle 11g) and a document drop - synthetic data only (TESTPATIENT, DOB
01/15/1970, ids that cannot be real). It writes ONLY into throwaway test databases: a SQL Server database whose name starts
with oregon_sync_test, and the ML schema of an Oracle Express Edition (database name XE) that holds no other table.

    ds = build_dataset(1)                    # 12 patients + EHR charts + document drop description (pure)
    after = mutate(ds)                       # the Phase 2 changes: new patient, rescheduled / deleted appointment, edited problem
    apply_pm(conn, ds)                       # CREATE + INSERT in an empty oregon_sync_test* database (autocommit connection)
    apply_ehr(conn, ds)                      # (re)creates the ML tables of an XE schema and INSERTs
    apply_pm_changes(conn, ds, after); apply_ehr_changes(conn, ds, after)    # UPDATE / DELETE / INSERT of the difference
    write_attachments(Path("drop"), ds)      # drop/files/... + drop/metadata.csv (15 template columns)

Command line (passwords only from the environment: OREGON_SYNC_TEST_MSSQL_PASSWORD, OREGON_SYNC_TEST_ORACLE_PASSWORD):
    py -m oregon_sync.tools.make_synthetic_source attachments --out C:\\oregon_synthetic_drop [--seed 1]
    py -m oregon_sync.tools.make_synthetic_source pm --server HOST --port 1433 --user LOGIN --database oregon_sync_test_dryrun
    py -m oregon_sync.tools.make_synthetic_source ehr --dsn HOST:1521/XE [--phase2]    # user ML (the queries' schema)
--phase2 applies mutate() to a source loaded earlier with the same --seed.

The EHR tables and column types are those of the athenaFlow data dictionary (etl/meta/emr_dictionary/columns.csv) for every
column the signed-off segment queries (sql/oregon_migration_queries/3_ehr_extract) and the agent's changed_patients.sql
read; a test keeps them in step. The PM stub tables carry the keys and patient links the agent reads plus a few text
columns that stress the pipeline (NULL vs '', a leading backslash, comma, double quote, CRLF, non-ASCII, a long note)."""
from __future__ import annotations

import argparse
import copy
import csv
import io
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from oregon_sync.agent.sources import attachments

MSSQL_TEST_PREFIX = "oregon_sync_test"
ORACLE_SCHEMA = "ML"              # the signed-off queries name the schema: ML.PERSON, ML.EXTID, ...
ORACLE_TEST_DATABASES = ("XE",)   # Oracle Express Edition: never the client's athenaFlow database
REFERENCE_DATE = date(2026, 11, 23)
CREATED = datetime(2020, 1, 1)    # every initial row: far before any watermark, so only mutate() looks "changed"
DOB = datetime(1970, 1, 15)
CURRENT_XID = 10**35              # athenaFlow's current-version marker (XID = 1e35)
PM_SPACE = 1488220451000640       # EXTID space of the PM interface (the signed-off queries' constant)
EPOCH_1960 = datetime(1960, 1, 1)
MSSQL_DB_NAME_SQL = "SELECT DB_NAME()"
ORACLE_WHO_SQL = "SELECT USER, SYS_CONTEXT('USERENV', 'DB_NAME') FROM DUAL"
ORACLE_TABLES_SQL = "SELECT TABLE_NAME FROM USER_TABLES"
AUDIT = (("Created", "datetime NOT NULL"), ("LastModified", "datetime NOT NULL"))

# ---- PM stub schema (SQL Server types; primary key first, as the agent's PRIMARY_KEY / REFERENCE_KEY) -----------------
PM_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "PatientProfile": (("PatientProfileId", "int NOT NULL"), ("PatientId", "varchar(20)"), ("PatientStatusMId", "int"),
                       ("pstatus", "varchar(2)"), ("First", "nvarchar(35)"), ("Last", "nvarchar(60)"),
                       ("Middle", "nvarchar(35)"), ("Birthdate", "datetime"), ("Sex", "varchar(1)"),
                       ("Address1", "nvarchar(50)"), ("City", "nvarchar(30)"), ("GuarantorId", "int"),
                       ("EmployerId", "int")) + AUDIT,
    "PatientRace": (("PatientRaceId", "int NOT NULL"), ("PatientProfileId", "int NOT NULL"), ("PatientRaceMid", "int"))
                   + AUDIT,
    "PatientEthnicity": (("PatientEthnicityId", "numeric(19, 0) NOT NULL"), ("PatientProfileId", "int NOT NULL"),
                         ("PatientEthnicityMid", "int")) + AUDIT,
    "Guarantor": (("GuarantorId", "int NOT NULL"), ("PatientProfileId", "int"), ("First", "nvarchar(35)"),
                  ("Last", "nvarchar(60)"), ("EmployerId", "int")) + AUDIT,
    "Employer": (("EmployerId", "int NOT NULL"), ("Name", "nvarchar(60)")) + AUDIT,
    "PatientContacts": (("PatientContactsId", "int NOT NULL"), ("First", "nvarchar(35)"), ("Last", "nvarchar(60)")) + AUDIT,
    "PatientRelationship": (("PatientRelationshipId", "numeric(19, 0) NOT NULL"), ("PatientProfileId", "int NOT NULL"),
                            ("Type", "smallint NOT NULL"), ("RelatedPartyId", "int")) + AUDIT,
    "PatientInsurance": (("PatientInsuranceId", "int NOT NULL"), ("PatientProfileId", "int NOT NULL"),
                         ("InsuranceCarriersId", "int"), ("OrderForClaims", "smallint"), ("InsuredId", "varchar(30)"),
                         ("Inactive", "bit NOT NULL")) + AUDIT,
    "Appointments": (("AppointmentsId", "int NOT NULL"), ("ApptKind", "int"), ("OwnerId", "int"), ("ApptStart", "datetime"),
                     ("ApptStop", "datetime"), ("DoctorId", "int"), ("FacilityId", "int"), ("ApptTypeId", "int"),
                     ("Notes", "nvarchar(max)")) + AUDIT,
    "PatientVisit": (("PatientVisitId", "int NOT NULL"), ("PatientProfileId", "int NOT NULL"), ("AppointmentsId", "int"),
                     ("Visit", "datetime"), ("DoctorId", "int"), ("FacilityId", "int")) + AUDIT,
    "PatientVisitDiags": (("PatientVisitDiagsId", "int NOT NULL"), ("PatientVisitId", "int NOT NULL"),
                          ("ICD10Code", "varchar(10)"), ("ListOrder", "smallint")) + AUDIT,
    "PatientVisitProcs": (("PatientVisitProcsId", "int NOT NULL"), ("PatientVisitId", "int NOT NULL"),
                          ("CPTCode", "varchar(10)"), ("TotalFee", "money"), ("Units", "float"),
                          ("DateOfServiceFrom", "datetime")) + AUDIT,
    "DoctorFacility": (("DoctorFacilityId", "int NOT NULL"), ("ListName", "nvarchar(60)"), ("Type", "int")) + AUDIT,
    "MedLists": (("MedListsId", "int NOT NULL"), ("TableName", "varchar(30)"), ("Description", "varchar(255)")) + AUDIT,
    "InsuranceCarriers": (("InsuranceCarriersId", "int NOT NULL"), ("Name", "nvarchar(60)")) + AUDIT,
    "ApptType": (("ApptTypeId", "int NOT NULL"), ("Name", "nvarchar(60)")) + AUDIT,
    "Language": (("LanguageId", "int NOT NULL"), ("ShortDescription", "nvarchar(60)")) + AUDIT,
}
PM_KEYS = {table: (columns[0][0],) for table, columns in PM_COLUMNS.items()}


def _c(spec: str) -> tuple[tuple[str, str, bool], ...]:
    """'NAME:TYPE[:M]' items separated by spaces -> (name, dictionary type, mandatory)."""
    out = []
    for item in spec.split():
        name, sql_type, *flag = item.split(":")
        out.append((name, sql_type, flag == ["M"]))
    return tuple(out)


# ---- EHR schema: athenaFlow data dictionary types, only the columns the signed-off queries read ------------------------
N38, D = "NUMBER(38,0)", "DATE"
EHR_COLUMNS: dict[str, tuple[tuple[str, str, bool], ...]] = {
    "PERSON": _c(f"PID:{N38}:M PATIENTID:VARCHAR2(20) PSTATUS:VARCHAR2(1) ISPATIENT:VARCHAR2(1) LASTNAME:VARCHAR2(35) "
                 f"FIRSTNAME:VARCHAR2(35) MIDDLENAME:VARCHAR2(35) DATEOFBIRTH:{D} SEX:VARCHAR2(1) NKDA:{N38} "
                 f"HOMELOCATION:{N38}:M RESPPROVID:{N38}:M SENSITIVECHART:{N38} USEREXCLUSIONTYPE:NUMBER(1,0) "
                 f"DB_CREATE_DATE:{D} DB_UPDATED_DATE:{D}"),
    "EXTID": _c(f"INTERNALID:{N38}:M EXTERNALID:VARCHAR2(20):M EXTERNALSPACE:{N38}:M"),
    "EXTIDSPACE": _c(f"EXTERNALSPACE:{N38}:M DESCRIPTION:VARCHAR2(40)"),
    "ML_MERGEAUDIT": _c(f"SOURCEID:{N38}:M DESTID:{N38}:M"),
    "LOCREG": _c(f"LOCID:{N38}:M PARENTID:{N38} NAME:VARCHAR2(70)"),
    "USR": _c(f"PVID:{N38}:M LASTNAME:VARCHAR2(25) FIRSTNAME:VARCHAR2(25)"),
    "DOCTYPES": _c(f"DTID:{N38}:M DESCRIPTION:VARCHAR2(32)"),
    "DOCUMENT": _c(f"SDID:{N38}:M PID:{N38}:M STATUS:VARCHAR2(1) CLINICALDATE:{N38} LOCOFCARE:{N38}:M DOCTYPE:{N38} "
                   f"SUMMARY:VARCHAR2(64) USRID:{N38} PUBUSER:{N38} MIMETYPE:VARCHAR2(50) XID:{N38} FINALSIGN:{N38} "
                   f"ORIGIN:VARCHAR2(1) SOURCENAME:VARCHAR2(256) EXTDOCID:VARCHAR2(30) CONFTYPE:{N38} "
                   f"VISDOCID:VARCHAR2(12) DB_CREATE_DATE:{D} DB_UPDATED_DATE:{D}"),
    "MASTERDIAGNOSIS": _c("MASTERDIAGNOSISID:NUMBER(10,0):M CODE:VARCHAR2(20):M CODETYPE:NUMBER(5,0):M "
                          "LONGDESCRIPTION:VARCHAR2(255):M"),
    "PROBLEM": _c(f"PRID:{N38}:M SPRID:{N38}:M PID:{N38}:M XID:{N38} CHANGE:{N38} STOPREASON:VARCHAR2(1) "
                  f"QUALIFIER:VARCHAR2(5) STOPDATE:{D} ONSETDATE:{D} DESCRIPTION:VARCHAR2(255):M CODE:VARCHAR2(20) "
                  f"SDID:{N38} PUBUSER:{N38} SNOMEDMASTERDIAGNOSISID:NUMBER(10,0) ICD10MASTERDIAGNOSISID:NUMBER(10,0) "
                  f"APROXONSETDATE:VARCHAR2(16) DB_CREATE_DATE:{D} DB_UPDATED_DATE:{D}"),
    "MEDICATE": _c(f"MID:{N38}:M PID:{N38}:M XID:{N38}:M CHANGE:{N38} STOPDATE:{D} RXNORMIDENTIFIER:VARCHAR2(100) "
                   f"NDCLABPROD:VARCHAR2(9) NDCPACKAGE:VARCHAR2(2) DESCRIPTION:VARCHAR2(252) INSTRUCTIONS:VARCHAR2(1400) "
                   f"DOSESTRING:VARCHAR2(255) STARTDATE:{D} COMMENTS:VARCHAR2(4000) STOPREASON:VARCHAR2(1) "
                   f"MEDCATEGORY:VARCHAR2(1) SDID:{N38} PUBUSER:{N38} DB_CREATE_DATE:{D} DB_UPDATED_DATE:{D}"),
    "ALLERGY": _c(f"AID:{N38}:M PID:{N38}:M XID:{N38}:M CHANGE:{N38} STOPREASON:VARCHAR2(1) STOPDATE:{D} "
                  f"NDCLABPROD:VARCHAR2(9) NDCPACKAGE:VARCHAR2(2) RASH:VARCHAR2(1) GI:VARCHAR2(1) HEME:VARCHAR2(1) "
                  f"RESP:VARCHAR2(1) SHOCK:VARCHAR2(1) OTHER:VARCHAR2(1) NAME:VARCHAR2(60) ONSETDATE:{D} "
                  f"DESCRIPTION:VARCHAR2(256) ALLCLASS:VARCHAR2(1) SNOMED:{N38} APROXONSETDATE:VARCHAR2(16) SDID:{N38} "
                  f"PUBUSER:{N38} DB_CREATE_DATE:{D} DB_UPDATED_DATE:{D}"),
    "IMMUNIZATION": _c(f"IMMUNIZATIONID:NUMBER(19,0):M PID:NUMBER(19,0):M CVXCODE:VARCHAR2(10) VACCINENAME:VARCHAR2(255) "
                       f"MEDICALDISPLAYNAME:VARCHAR2(255) ADMINISTEREDDATE:{D} ROUTECODE:VARCHAR2(20) ROUTE:VARCHAR2(30) "
                       f"SITECODE:VARCHAR2(20) SITE:VARCHAR2(30) LOTNUMBER:VARCHAR2(30) MANUFACTURER:VARCHAR2(50) "
                       f"MANUFACTURERCODE:VARCHAR2(20) EXPIRATIONDATE:{D} ADMINISTEREDDOSE:FLOAT(126) "
                       f"ADMINISTEREDDOSEUNITS:VARCHAR2(20) VISPUBLISHEDDATE:{D} VISGIVENDATE:{D} HISTORICAL:VARCHAR2(1):M "
                       f"SIGNED:VARCHAR2(1):M SDID:NUMBER(19,0):M SIGNEDBYPVID:NUMBER(19,0) ADMINISTEREDBYPVID:NUMBER(19,0) "
                       f"DB_CREATE_DATE:{D}:M DB_UPDATED_DATE:{D}:M SIGNEDDATE:{D} WASGIVEN:VARCHAR2(1):M "
                       f"INACTIVE:VARCHAR2(1):M FILEDINERROR:VARCHAR2(1):M"),
    "OBSHEAD": _c(f"HDID:{N38}:M NAME:VARCHAR2(16):M UNIT:VARCHAR2(20) LOINCCODE:VARCHAR2(12) DESCRIPTION:VARCHAR2(220) "
                  "OBSTYPE:VARCHAR2(2)"),
    "OBS": _c(f"OBSID:{N38}:M PID:{N38}:M SDID:{N38} OBSDATE:{D} HDID:{N38} OBSVALUE:VARCHAR2(2000) XID:{N38}:M "
              f"CHANGE:{N38} PUBUSER:{N38} DB_CREATE_DATE:{D} DB_UPDATED_DATE:{D}"),
    "FHXRELATIONSHIP": _c(f"FHXRELATIONSHIPID:{N38}:M RELATION:VARCHAR2(255):M DESCRIPTION:VARCHAR2(255):M"),
    "FAMILYHEALTHHISTORY": _c(f"FAMILYHEALTHHISTORYID:{N38}:M PID:{N38}:M INACTIVE:VARCHAR2(1):M "
                              f"FHXRELATIONSHIPID:{N38}:M SNOMEDMASTERDIAGNOSISID:NUMBER(10,0) DESCRIPTION:VARCHAR2(255):M "
                              f"FHXCOMMENTS:VARCHAR2(4000) SIGNEDDATE:{D} FILEDINERROR:VARCHAR2(1):M DB_CREATE_DATE:{D}:M "
                              f"DB_UPDATED_DATE:{D}:M"),
    "APPT": _c(f"ID:{N38}:M PID:{N38} DB_CREATE_DATE:{D} DB_UPDATED_DATE:{D}"),        # changed_patients.sql only
    "ORDERS": _c(f"ORDERID:{N38}:M PID:{N38}:M DB_CREATE_DATE:{D} DB_UPDATED_DATE:{D}"),  # changed_patients.sql only
}
EHR_KEYS = {"PERSON": ("PID",), "EXTID": ("INTERNALID", "EXTERNALSPACE"), "EXTIDSPACE": ("EXTERNALSPACE",),
            "ML_MERGEAUDIT": ("SOURCEID", "DESTID"), "LOCREG": ("LOCID",), "USR": ("PVID",), "DOCTYPES": ("DTID",),
            "DOCUMENT": ("SDID",), "MASTERDIAGNOSIS": ("MASTERDIAGNOSISID",), "PROBLEM": ("PRID",), "MEDICATE": ("MID",),
            "ALLERGY": ("AID",), "IMMUNIZATION": ("IMMUNIZATIONID",), "OBSHEAD": ("HDID",), "OBS": ("OBSID",),
            "FHXRELATIONSHIP": ("FHXRELATIONSHIPID",), "FAMILYHEALTHHISTORY": ("FAMILYHEALTHHISTORYID",), "APPT": ("ID",),
            "ORDERS": ("ORDERID",)}


_PERSON_COLS = ("Record Number Category 1", "Client Record Number 1", "Last Name", "First Name", "DOB")
_AUDIT_COLS = ("src_entered_in_document", "src_entered_location", "src_signed_by", "src_db_created", "src_db_updated")
_FLAG_COLS = ("include_flag", "exclude_reason")
# The header of every output of the signed-off queries (sql/oregon_migration_queries/3_ehr_extract), as the runner writes
# it (clinical_extract.column_name: unquoted aliases lower case). A test parses the query files and compares.
EHR_OUTPUT_COLUMNS: dict[str, tuple[str, ...]] = {
    "EHR_S00_patient_scope": _PERSON_COLS[:4] + (
        "Middle Name", "DOB", "Legal Sex", "src_ehr_mrn", "src_ehr_pid", "src_ehr_status", "src_live_charts_for_pm_id",
        "src_nkda", "src_home_location", "home_location_expected", "src_responsible_provider", "restricted_chart",
        "other_id_spaces", "chart_merges", "src_last_signed_document"),
    "EHR_S01_problems": _PERSON_COLS + (
        "Sex", "Problem Code Type", "Problem Code", "ICD-10 Codes", "Start Date", "Status", "Problem Note", "End Date",
        "Extraction Date", "src_ehr_mrn", "src_problem_id", "src_qualifier", "src_code", "src_stop_reason") + _AUDIT_COLS
        + _FLAG_COLS,
    "EHR_S02_medications": _PERSON_COLS + (
        "Legal Sex", "Medication Name", "Medication ID", "Concept Type", "Sig", "Fill Date", "Start Date", "Stop Date",
        "Stop Reason", "Status", "Note", "Extraction Date", "src_ehr_mrn", "src_medication_id", "src_stop_reason",
        "src_med_category") + _AUDIT_COLS + _FLAG_COLS,
    "EHR_S03_allergies": _PERSON_COLS + (
        "Legal Sex", "Allergy Code", "Allergy Concept Type", "Allergy Name", "Onset Date", "Allergy Status", "Notes",
        "Extraction Date", "Allergy Reaction 1", "Allergy Reaction Severity 1", "src_ehr_mrn", "src_allergy_id",
        "src_allergy_class", "src_snomed", "src_reaction_flags", "src_approx_onset", "src_stop_reason", "src_stop_date")
        + _AUDIT_COLS + _FLAG_COLS,
    "EHR_S04_immunizations": _PERSON_COLS + (
        "Legal Sex", "Genus ID", "Genus Name", "Concept Type", "Administered Date", "Vaccinator", "Route", "Vaccine Site",
        "Lot Number", "Manufacturer of the Vaccine", "Expiration Date", "Extraction Date", "Amount", "Units", "Date on VIS",
        "VIS Given", "src_ehr_mrn", "src_immunization_id", "src_historical", "src_signed") + _AUDIT_COLS
        + ("src_signed_date", "src_was_given") + _FLAG_COLS,
    "EHR_S05_vitals_A": _PERSON_COLS + (
        "Legal Sex", "Vital Name", "Value", "Units", "Date Recorded", "Time Recorded", "src_ehr_mrn", "src_obs_name",
        "src_obs_id") + _AUDIT_COLS + _FLAG_COLS,
    "EHR_S05_vitals_B": ("HDID", "NAME", "DESCRIPTION", "LOINCCODE", "UNIT", "OBSTYPE"),
    "EHR_S06_social_history_A": _PERSON_COLS + (
        "Legal Sex", "Section Name", "Notes", "Note Date", "src_ehr_mrn", "src_obs_name", "src_obs_id"),
    "EHR_S06_social_history_B": ("HDID", "NAME", "DESCRIPTION", "OBSTYPE"),
    "EHR_S07_family_history": _PERSON_COLS + (
        "Legal Sex", "Section Name", "Notes", "Note Date", "src_ehr_mrn", "src_table", "src_id"),
    "EHR_S08_surgical_history": _PERSON_COLS + (
        "Sex", "Procedure Code Type", "Procedure", "Surgery Date", "Note", "src_ehr_mrn", "src_problem_id",
        "src_approx_date", "src_source") + _FLAG_COLS,
    "EHR_S09_documents_index": _PERSON_COLS + (
        "Legal Sex", "Department", "Document Date/Time", "Document Category", "Document Label", "Document Link",
        "Internal Notes/Description", "Notes", "Deleted Y/N", "src_ehr_mrn", "src_document_id", "src_doc_type",
        "src_category", "src_status", "src_mimetype", "src_location_id", "src_addenda", "src_signed_by",
        "src_final_signature", "src_owner_pvid", "src_signer_pvid", "src_origin", "src_external_source", "src_external_doc_id", "src_confidentiality",
        "src_visible_doc_id", "src_db_created", "src_db_updated", "practice_owned") + _FLAG_COLS,
}
VITALS_LOOKUP = ("WEIGHT", "HEIGHT", "BMI", "BP ", "BLOOD PRESS", "PULSE", "TEMP", "RESP", "O2", "OXIM", "SPO2", "HEAD CIRC",
                 "WAIST", "PAIN")
SOCIAL_LOOKUP = ("SMOK", "TOBAC", "CIGAR", "VAP", "ALCOH", "ETOH", "DRINK", "DRUG USE", "SUBSTANCE", "EXERC", "OCCUP",
                 "MARITAL", "CAFF", "SEXUAL")


class _ServerNow:
    """The database server's current time: rendered as SYSDATE (never a bind), so a changed row is newer than the
    watermark the agent read from the same server. One instance; copies are the same object."""

    def __repr__(self) -> str:
        return "SERVER_NOW"

    def __copy__(self) -> _ServerNow:
        return self

    def __deepcopy__(self, memo: dict) -> _ServerNow:
        return self


SERVER_NOW = _ServerNow()


class GuardError(RuntimeError):
    """The target is not a throwaway test database: nothing was written. Carries a code only."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Document:
    row: dict[str, str]            # the 15 manifest columns
    content: bytes | None          # None: listed in the manifest, file never written (FILE_MISSING)


@dataclass(frozen=True)
class Dataset:
    seed: int
    today: date
    pm: dict[str, tuple[dict[str, Any], ...]]
    ehr: dict[str, tuple[dict[str, Any], ...]]
    documents: tuple[Document, ...]
    roles: dict[str, int] = field(default_factory=dict)   # what the e2e test asserts on -> profile / appointment / SPRID id
    extraction_date: date = REFERENCE_DATE   # the day the EHR queries run (their "Extraction Date" = SYSDATE)


@dataclass(frozen=True)
class Change:
    table: str
    op: str                        # insert | update | delete
    key: tuple[Any, ...]
    row: dict[str, Any]            # the new row (insert / update) or the old one (delete)
    changed: tuple[str, ...] = ()  # update: the columns whose value differs


# ---- the dataset (pure) -----------------------------------------------------------------------------------------------

def _pm(table: str, **values: Any) -> dict[str, Any]:
    columns = [c for c, _ in PM_COLUMNS[table]]
    unknown = set(values) - set(columns)
    if unknown:
        raise KeyError(f"{table}: unknown columns {sorted(unknown)}")
    row = {c: values.get(c) for c in columns}
    row["Created"] = values.get("Created", CREATED)
    row["LastModified"] = values.get("LastModified", CREATED)
    return row


def _ehr(table: str, **values: Any) -> dict[str, Any]:
    columns = [c for c, _, _ in EHR_COLUMNS[table]]
    unknown = set(values) - set(columns)
    if unknown:
        raise KeyError(f"{table}: unknown columns {sorted(unknown)}")
    row = {c: values.get(c) for c in columns}
    for stamp in ("DB_CREATE_DATE", "DB_UPDATED_DATE"):
        if stamp in row and row[stamp] is None:
            row[stamp] = CREATED
    return row


def clinical_date(when: datetime) -> int:
    """athenaFlow DOCUMENT.CLINICALDATE: microseconds since 01/01/1960."""
    return int((when - EPOCH_1960).total_seconds()) * 1_000_000


FIRST_NAMES = ("ANN", "BEN", "Zo\u00eb", "DAN", "EVE", "FAY", "GUS", "HAL", "IVY", "JON", "KIM", "LEO")
LONG_NOTE = "TEST NOTE " * 300   # 3,000 characters, no NUL


def _pm_rows(seed: int, today: date) -> tuple[dict[str, tuple[dict, ...]], dict[str, int]]:
    base = 9_000_000 + seed * 1_000
    pid = {n: base + n for n in range(1, 13)}
    patient_id = {n: f"TST{seed:02d}{n:03d}" for n in range(1, 13)}
    patient_id[8] = None                                    # no PM PatientId: never sent to the EHR, excluded by the ETL
    guarantor, employer, contact = base + 101, base + 201, base + 301
    addresses = {4: "1 TEST ST, APT 2", 5: "\\TEST\\SUITE 5", 6: 'TEST "QUOTED" HOUSE'}
    middles = {3: "", 4: None}
    profiles = tuple(_pm(
        "PatientProfile", PatientProfileId=pid[n], PatientId=patient_id[n], PatientStatusMId=1,
        pstatus="O" if n == 7 else "A", First=FIRST_NAMES[n - 1], Last="TESTPATIENT", Middle=middles.get(n, "Q"),
        Birthdate=DOB, Sex="F" if n % 2 else "M", Address1=addresses.get(n, f"{n} TEST ROAD"), City="TESTVILLE",
        GuarantorId=guarantor if n in (1, 2) else None, EmployerId=employer if n == 1 else None) for n in range(1, 13))

    def at(days: int, hour: int, minute: int = 0) -> datetime:
        return datetime.combine(today + timedelta(days=days), time(hour, minute))

    appts = {  # appointment id offset -> (patient n or None, kind, start, notes)
        1: (1, 1, at(10, 9), "TEST FOLLOW-UP"), 2: (1, 1, at(-30, 11), None), 3: (2, 1, at(0, 10, 30), ""),
        4: (3, 1, at(5, 15), "TEST NEW PATIENT"), 5: (6, 1, at(20, 8), "LINE ONE\r\nLINE TWO"),
        6: (9, 1, at(-60, 13), LONG_NOTE), 7: (None, 2, at(1, 12), "TEST BLOCK"), 8: (7, 1, at(-90, 9), None),
    }
    aid = {k: base + 600 + k for k in appts}
    rows = {
        "PatientProfile": profiles,
        "PatientRace": tuple(_pm("PatientRace", PatientRaceId=base + 50 + n, PatientProfileId=pid[n], PatientRaceMid=1)
                             for n in (1, 2, 3)),
        "PatientEthnicity": tuple(_pm("PatientEthnicity", PatientEthnicityId=Decimal(base + 60 + n), PatientProfileId=pid[n],
                                      PatientEthnicityMid=3) for n in (1, 2, 3)),
        "Guarantor": (_pm("Guarantor", GuarantorId=guarantor, PatientProfileId=pid[1], First="ANN", Last="TESTPATIENT",
                          EmployerId=employer + 1),),
        "Employer": (_pm("Employer", EmployerId=employer, Name="TEST EMPLOYER, INC."),
                     _pm("Employer", EmployerId=employer + 1, Name="TEST GUARANTOR EMPLOYER")),
        "PatientContacts": (_pm("PatientContacts", PatientContactsId=contact, First="CONTACT", Last="TESTPATIENT"),
                            _pm("PatientContacts", PatientContactsId=contact + 1, First="OTHER", Last="TESTPATIENT")),
        "PatientRelationship": (
            _pm("PatientRelationship", PatientRelationshipId=Decimal(base + 401), PatientProfileId=pid[1], Type=5,
                RelatedPartyId=contact),
            _pm("PatientRelationship", PatientRelationshipId=Decimal(base + 402), PatientProfileId=pid[2], Type=5,
                RelatedPartyId=contact),
            _pm("PatientRelationship", PatientRelationshipId=Decimal(base + 403), PatientProfileId=pid[4], Type=1,
                RelatedPartyId=contact + 1)),
        "PatientInsurance": tuple(
            _pm("PatientInsurance", PatientInsuranceId=base + 500 + k, PatientProfileId=pid[n], InsuranceCarriersId=1,
                OrderForClaims=order, InsuredId=f"TESTMEMBER{n:02d}{order}", Inactive=False)
            for k, (n, order) in enumerate(((1, 1), (1, 2), (2, 1), (4, 1), (10, 1)), start=1)),
        "Appointments": tuple(
            _pm("Appointments", AppointmentsId=aid[k], ApptKind=kind, OwnerId=pid[n] if n else 1, ApptStart=start,
                ApptStop=start + timedelta(minutes=30), DoctorId=1, FacilityId=2, ApptTypeId=1, Notes=notes)
            for k, (n, kind, start, notes) in appts.items()),
        "PatientVisit": (_pm("PatientVisit", PatientVisitId=base + 701, PatientProfileId=pid[1], AppointmentsId=aid[2],
                             Visit=appts[2][2], DoctorId=1, FacilityId=2),
                         _pm("PatientVisit", PatientVisitId=base + 702, PatientProfileId=pid[9], AppointmentsId=aid[6],
                             Visit=appts[6][2], DoctorId=1, FacilityId=2)),
        "PatientVisitDiags": (_pm("PatientVisitDiags", PatientVisitDiagsId=base + 801, PatientVisitId=base + 701,
                                  ICD10Code="G43.909", ListOrder=1),
                              _pm("PatientVisitDiags", PatientVisitDiagsId=base + 802, PatientVisitId=base + 701,
                                  ICD10Code="R51.9", ListOrder=2)),
        "PatientVisitProcs": (_pm("PatientVisitProcs", PatientVisitProcsId=base + 901, PatientVisitId=base + 701,
                                  CPTCode="99213", TotalFee=Decimal("120.50"), Units=1.0, DateOfServiceFrom=appts[2][2]),),
        "DoctorFacility": (_pm("DoctorFacility", DoctorFacilityId=1, ListName="TESTDOC, ALEX", Type=1),
                           _pm("DoctorFacility", DoctorFacilityId=2, ListName="TEST NEURO CLINIC", Type=2)),
        "MedLists": (_pm("MedLists", MedListsId=1, TableName="PatientProfileStatus", Description="Active"),
                     _pm("MedLists", MedListsId=2, TableName="PatientProfileStatus", Description="Obsolete - duplicate"),
                     _pm("MedLists", MedListsId=3, TableName="Ethnicity", Description="Not Hispanic or Latino")),
        "InsuranceCarriers": (_pm("InsuranceCarriers", InsuranceCarriersId=1, Name="TEST CARRIER"),),
        "ApptType": (_pm("ApptType", ApptTypeId=1, Name="TEST FOLLOW UP"),),
        "Language": (_pm("Language", LanguageId=1, ShortDescription="English"),),
    }
    roles = {"obsolete": pid[7], "no_patient_id": pid[8], "shared_guarantor_a": pid[1], "shared_guarantor_b": pid[2],
             "appointment_today": pid[2], "past_visit": pid[1], "rescheduled_appointment": aid[1],
             "deleted_appointment": aid[4], "new_patient": base + 13}
    return rows, roles


def _ehr_rows(seed: int, pm_rows: Mapping[str, Sequence[dict]], today: date) -> tuple[dict[str, tuple[dict, ...]], int]:
    """EHR charts for every PM patient with a PatientId except the obsolete one; patient 1 carries one row of every
    segment shape, patient 4 the problem mutate() edits. Returns (rows, SPRID of that problem)."""
    base = 8_000_000 + seed * 1_000
    people = [p for p in pm_rows["PatientProfile"] if p["PatientId"] and p["pstatus"] != "O"]
    pid = {p["PatientProfileId"] % 1000: base + p["PatientProfileId"] % 1000 for p in people}
    visit = datetime.combine(today - timedelta(days=30), time(11, 0))
    sdid = base + 601
    persons = tuple(_ehr("PERSON", PID=pid[n], PATIENTID=f"TSTMRN{seed:02d}{n:03d}", PSTATUS="A", ISPATIENT="Y",
                         LASTNAME="TESTPATIENT", FIRSTNAME=FIRST_NAMES[n - 1], DATEOFBIRTH=DOB, SEX="F" if n % 2 else "M",
                         NKDA=0, HOMELOCATION=1, RESPPROVID=1, SENSITIVECHART=0, USEREXCLUSIONTYPE=0)
                    for n in sorted(pid))
    extids = tuple(_ehr("EXTID", INTERNALID=pid[p["PatientProfileId"] % 1000], EXTERNALID=p["PatientId"],
                        EXTERNALSPACE=PM_SPACE) for p in people)
    one, four = pid[1], pid[4]
    problem = {"XID": CURRENT_XID, "CHANGE": 2, "SDID": sdid, "PUBUSER": 1}
    rows = {
        "PERSON": persons, "EXTID": extids,
        "EXTIDSPACE": (_ehr("EXTIDSPACE", EXTERNALSPACE=PM_SPACE, DESCRIPTION="TEST PM SPACE"),),
        "ML_MERGEAUDIT": (),
        "LOCREG": (_ehr("LOCREG", LOCID=1, PARENTID=None, NAME="TEST NEURO CLINIC"),),
        "USR": (_ehr("USR", PVID=1, LASTNAME="TESTDOC", FIRSTNAME="ALEX"),),
        "DOCTYPES": (_ehr("DOCTYPES", DTID=1, DESCRIPTION="Office Visit"),),
        "DOCUMENT": (_ehr("DOCUMENT", SDID=sdid, PID=one, STATUS="S", CLINICALDATE=clinical_date(visit), LOCOFCARE=1,
                          DOCTYPE=1, SUMMARY="Follow-up, migraine", USRID=1, PUBUSER=1, MIMETYPE="text/plain", XID=0,
                          FINALSIGN=1, ORIGIN="I", CONFTYPE=0, VISDOCID="TV0001"),),
        "MASTERDIAGNOSIS": (_ehr("MASTERDIAGNOSIS", MASTERDIAGNOSISID=1, CODE="37796009", CODETYPE=2,
                                 LONGDESCRIPTION="TEST SNOMED MIGRAINE"),
                            _ehr("MASTERDIAGNOSIS", MASTERDIAGNOSISID=2, CODE="G43.909", CODETYPE=8,
                                 LONGDESCRIPTION="TEST ICD-10 MIGRAINE"),
                            _ehr("MASTERDIAGNOSIS", MASTERDIAGNOSISID=3, CODE="80146002", CODETYPE=2,
                                 LONGDESCRIPTION="TEST SNOMED APPENDECTOMY")),
        "PROBLEM": (
            _ehr("PROBLEM", PRID=base + 151, SPRID=base + 101, PID=one, ONSETDATE=datetime(2020, 3, 1),
                 DESCRIPTION="TEST MIGRAINE, CHRONIC", SNOMEDMASTERDIAGNOSISID=1, ICD10MASTERDIAGNOSISID=2, **problem),
            _ehr("PROBLEM", PRID=base + 152, SPRID=base + 102, PID=one, DESCRIPTION="TEST UNCODED CONCERN", **problem),
            _ehr("PROBLEM", PRID=base + 153, SPRID=base + 103, PID=one, QUALIFIER="FH OF", DESCRIPTION="TEST DIABETES",
                 ONSETDATE=datetime(2019, 1, 1), **problem),
            _ehr("PROBLEM", PRID=base + 154, SPRID=base + 104, PID=one, QUALIFIER="S/P", DESCRIPTION="TEST APPENDECTOMY",
                 ONSETDATE=datetime(2001, 6, 1), SNOMEDMASTERDIAGNOSISID=3, **problem),
            _ehr("PROBLEM", PRID=base + 155, SPRID=base + 105, PID=four, ONSETDATE=datetime(2021, 5, 1),
                 DESCRIPTION="TEST TENSION HEADACHE", ICD10MASTERDIAGNOSISID=2, **problem)),
        "MEDICATE": (_ehr("MEDICATE", MID=base + 201, PID=one, XID=CURRENT_XID, CHANGE=2, RXNORMIDENTIFIER="000000001",
                          DESCRIPTION="TEST MEDICATION 10 MG", INSTRUCTIONS="1 tab daily, with food",
                          STARTDATE=datetime(2022, 1, 1), COMMENTS=LONG_NOTE, MEDCATEGORY="R", SDID=sdid, PUBUSER=1),),
        "ALLERGY": (_ehr("ALLERGY", AID=base + 301, PID=one, XID=CURRENT_XID, CHANGE=2, NDCLABPROD="000000001",
                         NDCPACKAGE="01", RASH="Y", NAME="TEST ALLERGEN", ONSETDATE=datetime(2010, 1, 1),
                         DESCRIPTION='TEST "HIVES"', ALLCLASS="D", SDID=sdid, PUBUSER=1),),
        "IMMUNIZATION": (_ehr("IMMUNIZATION", IMMUNIZATIONID=base + 401, PID=one, CVXCODE="141", VACCINENAME="TEST FLU",
                              ADMINISTEREDDATE=datetime(2025, 10, 1), LOTNUMBER="TESTLOT1", ADMINISTEREDDOSE=0.5,
                              ADMINISTEREDDOSEUNITS="mL", HISTORICAL="N", SIGNED="Y", SDID=sdid, SIGNEDBYPVID=1,
                              ADMINISTEREDBYPVID=1, WASGIVEN="Y", INACTIVE="0", FILEDINERROR="N"),),
        "OBSHEAD": (_ehr("OBSHEAD", HDID=1, NAME="WEIGHT", UNIT="lb"), _ehr("OBSHEAD", HDID=2, NAME="BP SYSTOLIC", UNIT="mmHg"),
                    _ehr("OBSHEAD", HDID=3, NAME="BP DIASTOLIC", UNIT="mmHg"),
                    _ehr("OBSHEAD", HDID=4, NAME="SMOK STATUS", DESCRIPTION="Smoking status")),
        "OBS": tuple(_ehr("OBS", OBSID=base + 500 + k, PID=one, SDID=sdid, OBSDATE=visit, HDID=k, OBSVALUE=value,
                          XID=CURRENT_XID, CHANGE=2, PUBUSER=1)
                     for k, value in ((1, "150"), (2, "120"), (3, "80"), (4, "never smoker"))),
        "FHXRELATIONSHIP": (_ehr("FHXRELATIONSHIP", FHXRELATIONSHIPID=1, RELATION="Mother", DESCRIPTION="Mother"),),
        "FAMILYHEALTHHISTORY": (_ehr("FAMILYHEALTHHISTORY", FAMILYHEALTHHISTORYID=base + 701, PID=one, INACTIVE="N",
                                     FHXRELATIONSHIPID=1, DESCRIPTION="TEST HYPERTENSION", FHXCOMMENTS="age 50",
                                     SIGNEDDATE=datetime(2023, 2, 1), FILEDINERROR="N"),),
        "APPT": (), "ORDERS": (),
    }
    return rows, base + 105


def _documents(seed: int, pm_rows: Mapping[str, Sequence[dict]]) -> tuple[Document, ...]:
    """Three valid documents (patients 1, 2, 4) and three rejects, all on patient 1: a duplicate DOCUMENT_ID, an Excel
    scientific-notation id and a listed file that does not exist."""
    owners = {p["PatientProfileId"] % 1000: p["PatientId"] for p in pm_rows["PatientProfile"]}

    def doc(n: int, doc_id: str, file_name: str, content: bytes | None) -> Document:
        row = dict.fromkeys(attachments.COLUMNS, "")
        row.update(PM_PATIENT_ID=owners[n], EHR_MRN=f"TSTMRN{seed:02d}{n:03d}", PATIENT_LAST_NAME="TESTPATIENT",
                   PATIENT_FIRST_NAME=FIRST_NAMES[n - 1], PATIENT_DOB="01/15/1970", PATIENT_SEX="F", DOCUMENT_ID=doc_id,
                   DOCUMENT_TYPE="Clinical Document", DOCUMENT_DESCRIPTION="TEST SCANNED LETTER, PAGE 1",
                   DOCUMENT_DATE="01/15/2026", PROVIDER_NAME="TESTDOC, ALEX", LOCATION_OF_CARE="TEST NEURO CLINIC",
                   SIGNED_STATUS="Signed", FILE_NAME=file_name, FILE_PATH=f"files/{file_name}")
        return Document(row, content)

    def pdf(label: str) -> bytes:
        return f"%PDF-1.4\n% synthetic TESTPATIENT document {label}\n".encode("ascii")

    first = f"TSTDOC{seed:02d}001"
    return (doc(1, first, f"{first}.pdf", pdf(first)),
            doc(2, f"TSTDOC{seed:02d}002", f"TSTDOC{seed:02d}002.pdf", pdf("2")),
            doc(4, f"TSTDOC{seed:02d}003", f"TSTDOC{seed:02d}003.pdf", pdf("3")),
            doc(1, first, f"TSTDOC{seed:02d}001_copy.pdf", pdf("copy")),          # DUPLICATE_DOCUMENT_ID
            doc(1, "1.23E+12", f"TSTDOC{seed:02d}sci.pdf", pdf("sci")),          # ID_SCIENTIFIC_NOTATION
            doc(1, f"TSTDOC{seed:02d}004", f"TSTDOC{seed:02d}004.pdf", None))    # FILE_MISSING


def build_dataset(seed: int, today: date = REFERENCE_DATE) -> Dataset:
    """The synthetic source for `seed` (ids differ per seed, structure does not); `today` places the appointment of the
    day and splits future from past appointments."""
    pm_rows, roles = _pm_rows(seed, today)
    ehr_rows, edited = _ehr_rows(seed, pm_rows, today)
    return Dataset(seed, today, pm_rows, ehr_rows, _documents(seed, pm_rows), {**roles, "edited_problem": edited}, today)


def mutate(dataset: Dataset) -> Dataset:
    """The Phase 2 changes on a copy: one new patient (demographics only), the patient-1 future appointment moved by a week
    (same AppointmentsId, new time), the patient-3 future appointment deleted, and the patient-4 problem edited the way
    athenaFlow versions an entry (old row superseded: XID set; a new current row with the same SPRID)."""
    pm_rows = copy.deepcopy(dataset.pm)
    ehr_rows = copy.deepcopy(dataset.ehr)
    roles = dataset.roles
    stamp = datetime.combine(dataset.today, time(9, 0))
    n = roles["new_patient"] % 1000
    pm_rows["PatientProfile"] += (_pm(
        "PatientProfile", PatientProfileId=roles["new_patient"], PatientId=f"TST{dataset.seed:02d}{n:03d}",
        PatientStatusMId=1, pstatus="A", First="MAY", Last="TESTPATIENT", Middle="Q", Birthdate=DOB, Sex="F",
        Address1=f"{n} TEST ROAD", City="TESTVILLE", Created=stamp, LastModified=stamp),)
    appointments = []
    for appt in pm_rows["Appointments"]:
        if appt["AppointmentsId"] == roles["deleted_appointment"]:
            continue
        if appt["AppointmentsId"] == roles["rescheduled_appointment"]:
            start = datetime.combine(appt["ApptStart"].date() + timedelta(days=7), time(14, 0))
            appt = {**appt, "ApptStart": start, "ApptStop": start + timedelta(minutes=30), "LastModified": stamp}
        appointments.append(appt)
    pm_rows["Appointments"] = tuple(appointments)
    problems = []
    for problem in ehr_rows["PROBLEM"]:
        if problem["SPRID"] == roles["edited_problem"] and problem["XID"] == CURRENT_XID:
            problems.append({**problem, "XID": problem["PRID"], "DB_UPDATED_DATE": SERVER_NOW})
            problem = {**problem, "PRID": problem["PRID"] + 40, "CHANGE": 1, "DESCRIPTION": "TEST TENSION HEADACHE, EDITED",
                       "DB_CREATE_DATE": SERVER_NOW, "DB_UPDATED_DATE": SERVER_NOW}
        problems.append(problem)
    ehr_rows["PROBLEM"] = tuple(problems)
    return Dataset(dataset.seed, dataset.today, pm_rows, ehr_rows, dataset.documents, dict(roles),
                   dataset.extraction_date + timedelta(days=1))   # the delta's extract runs on a later day


# ---- derived views (pure) -----------------------------------------------------------------------------------------------

def owner_pairs(pm_rows: Mapping[str, Sequence[dict]], table: str) -> list[tuple[Any, int]]:
    """(row key, owning PatientProfileId) pairs of `table`, as the agent's PATIENT_KEY statements select them (only rows that
    exist, owners not NULL), sorted - what a snapshot holds and what a batch of those patients extracts."""
    profiles = pm_rows["PatientProfile"]
    guarantors = {g["GuarantorId"]: g for g in pm_rows["Guarantor"]}
    visits = {v["PatientVisitId"]: v["PatientProfileId"] for v in pm_rows["PatientVisit"]}
    if table == "PatientProfile":
        pairs = {(p["PatientProfileId"], p["PatientProfileId"]) for p in profiles}
    elif table == "Guarantor":
        pairs = {(p["GuarantorId"], p["PatientProfileId"]) for p in profiles if p["GuarantorId"] is not None}
    elif table == "Employer":
        pairs = {(p["EmployerId"], p["PatientProfileId"]) for p in profiles if p["EmployerId"] is not None}
        pairs |= {(guarantors[p["GuarantorId"]]["EmployerId"], p["PatientProfileId"]) for p in profiles
                  if p["GuarantorId"] in guarantors and guarantors[p["GuarantorId"]]["EmployerId"] is not None}
    elif table == "PatientContacts":
        pairs = {(r["RelatedPartyId"], r["PatientProfileId"]) for r in pm_rows["PatientRelationship"]
                 if r["Type"] == 5 and r["RelatedPartyId"] is not None}
    elif table == "Appointments":
        pairs = {(a["AppointmentsId"], a["OwnerId"]) for a in pm_rows["Appointments"] if a["ApptKind"] == 1}
    elif table in ("PatientVisitDiags", "PatientVisitProcs"):
        key = PM_KEYS[table][0]
        pairs = {(r[key], visits[r["PatientVisitId"]]) for r in pm_rows[table] if r["PatientVisitId"] in visits}
    else:
        key = PM_KEYS[table][0]
        pairs = {(r[key], r["PatientProfileId"]) for r in pm_rows[table]}
    existing = {r[PM_KEYS[table][0]] for r in pm_rows[table]}
    return sorted((k, o) for k, o in pairs if k in existing and o is not None)


def changes(table_keys: Mapping[str, tuple[str, ...]], before: Mapping[str, Sequence[dict]],
            after: Mapping[str, Sequence[dict]]) -> list[Change]:
    """Row-level difference per table, keyed by `table_keys`: deletes, updates (changed columns only), inserts - tables in
    the order of `table_keys`, rows in key order."""
    out: list[Change] = []
    for table, key in table_keys.items():
        old = {tuple(r[k] for k in key): r for r in before.get(table, ())}
        new = {tuple(r[k] for k in key): r for r in after.get(table, ())}
        out += [Change(table, "delete", k, old[k]) for k in sorted(old.keys() - new.keys())]
        for k in sorted(old.keys() & new.keys()):
            changed = tuple(c for c in new[k] if new[k][c] != old[k].get(c))
            if changed:
                out.append(Change(table, "update", k, new[k], changed))
        out += [Change(table, "insert", k, new[k]) for k in sorted(new.keys() - old.keys())]
    return out


def ehr_changed_patients(before: Dataset, after: Dataset) -> set[str]:
    """PM PatientIds of the charts with an EHR row that differs between the two datasets (what changed_patients.sql finds)."""
    pids = {c.row["PID"] for c in changes(EHR_KEYS, before.ehr, after.ehr) if "PID" in c.row}
    return {e["EXTERNALID"] for e in after.ehr["EXTID"] if e["INTERNALID"] in pids and e["EXTERNALSPACE"] == PM_SPACE}


def _d(value: Any) -> str:
    return value.strftime("%m/%d/%Y") if value else ""


def _dt(value: Any, server_now: datetime) -> str:
    value = server_now if value is SERVER_NOW else value
    return value.strftime("%m/%d/%Y %H:%M") if value else ""


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def ehr_outputs(dataset: Dataset, pm_patient_ids: Iterable[str], server_now: datetime
                ) -> dict[str, tuple[tuple[str, ...], list[list[str]]]]:
    """What the signed-off S00-S09 queries return for these PM PatientIds on this dataset (a stand-in for the Oracle run:
    the same headers - EHR_OUTPUT_COLUMNS -, the same row selection rules for the shapes the dataset holds, values formatted
    as the queries' TO_CHAR masks; SERVER_NOW dates read as `server_now`). Query key -> (header, rows); lookup outputs
    (S05 / S06 query B) do not depend on the patients."""
    ehr, wanted = dataset.ehr, set(pm_patient_ids)
    pm_of = {e["INTERNALID"]: e["EXTERNALID"] for e in ehr["EXTID"] if e["EXTERNALSPACE"] == PM_SPACE
             and e["EXTERNALID"] in wanted}
    people = {p["PID"]: p for p in ehr["PERSON"] if p["PID"] in pm_of and p["ISPATIENT"] == "Y" and p["PSTATUS"] != "O"}
    diagnoses = {(m["MASTERDIAGNOSISID"], m["CODETYPE"]): m for m in ehr["MASTERDIAGNOSIS"]}
    places = {loc["LOCID"]: loc["NAME"] for loc in ehr["LOCREG"]}
    users = {u["PVID"]: f"{u['LASTNAME']}, {u['FIRSTNAME']}" for u in ehr["USR"]}
    notes = {d["SDID"]: d for d in ehr["DOCUMENT"]}
    heads = {h["HDID"]: h for h in ehr["OBSHEAD"]}
    stamp = dataset.extraction_date.strftime("%m/%d/%Y")
    out: dict[str, list[dict[str, str]]] = {key: [] for key in EHR_OUTPUT_COLUMNS}

    def person(pid: int, sex: str = "Legal Sex") -> dict[str, str]:
        p = people[pid]
        return {"Record Number Category 1": "Legacy Patient ID", "Client Record Number 1": pm_of[pid],
                "Last Name": p["LASTNAME"], "First Name": p["FIRSTNAME"], "DOB": _d(p["DATEOFBIRTH"]), sex: _s(p["SEX"]),
                "src_ehr_mrn": p["PATIENTID"]}

    def audit(row: dict) -> dict[str, str]:
        note = notes.get(row["SDID"]) or {}
        return {"src_entered_in_document": _s(row["SDID"]), "src_entered_location": places.get(note.get("LOCOFCARE"), ""),
                "src_signed_by": users.get(row["PUBUSER"], ""), "src_db_created": _dt(row["DB_CREATE_DATE"], server_now),
                "src_db_updated": _dt(row["DB_UPDATED_DATE"], server_now)}

    def code(row: dict, column: str, kind: int) -> str:
        found = diagnoses.get((row[column], kind))
        return found["CODE"] if found else ""

    signed = {}
    for d in ehr["DOCUMENT"]:
        if d["STATUS"] == "S" and d["PID"] in people:
            signed[d["PID"]] = max(signed.get(d["PID"], 0), d["CLINICALDATE"])
    for pid, p in people.items():
        last = signed.get(pid)
        out["EHR_S00_patient_scope"].append(person(pid) | {
            "Middle Name": _s(p["MIDDLENAME"]), "src_ehr_pid": _s(pid), "src_ehr_status": _s(p["PSTATUS"]),
            "src_live_charts_for_pm_id": "1", "src_nkda": _s(p["NKDA"]), "src_home_location": places.get(p["HOMELOCATION"], ""),
            "home_location_expected": "N", "src_responsible_provider": users.get(p["RESPPROVID"], ""),
            "restricted_chart": "Y" if p["SENSITIVECHART"] == 1 or p["USEREXCLUSIONTYPE"] == 1 else "N",
            "chart_merges": "0", "src_last_signed_document": _d(EPOCH_1960 + timedelta(microseconds=last)) if last else ""})
    current = [r for r in ehr["PROBLEM"] if r["PID"] in people and r["XID"] == CURRENT_XID
               and r["CHANGE"] not in (10, 11, 12) and r["STOPREASON"] not in ("E", "T")]
    for r in (r for r in current if r["QUALIFIER"] not in ("FH OF", "S/P")):
        sn, i10 = code(r, "SNOMEDMASTERDIAGNOSISID", 2), code(r, "ICD10MASTERDIAGNOSISID", 8)
        out["EHR_S01_problems"].append(person(r["PID"], "Sex") | audit(r) | {
            "Problem Code Type": "SNOMED" if sn else "ICD-10" if i10 else "", "Problem Code": sn or i10, "ICD-10 Codes": i10,
            "Start Date": _d(r["ONSETDATE"]), "Status": "active", "Problem Note": r["DESCRIPTION"], "Extraction Date": stamp,
            "src_problem_id": _s(r["SPRID"]), "src_qualifier": _s(r["QUALIFIER"]), "src_code": _s(r["CODE"]),
            "include_flag": "Y" if sn or i10 else "N",
            "exclude_reason": "" if sn or i10 else "uncoded - Notesfield PROBLEMLIST"})
    for r in (r for r in current if r["QUALIFIER"] == "FH OF"):
        out["EHR_S07_family_history"].append(person(r["PID"]) | {
            "Section Name": "FAMILYHISTORY", "Notes": f"Family history of {r['DESCRIPTION']}", "Note Date": _d(r["ONSETDATE"]),
            "src_table": "PROBLEM FH OF", "src_id": _s(r["SPRID"])})
    for r in (r for r in current if r["QUALIFIER"] == "S/P"):
        sn = code(r, "SNOMEDMASTERDIAGNOSISID", 2)
        out["EHR_S08_surgical_history"].append(person(r["PID"], "Sex") | {
            "Procedure Code Type": "SNOMED" if sn else "", "Procedure": sn or r["DESCRIPTION"],
            "Surgery Date": _d(r["ONSETDATE"]), "Note": r["DESCRIPTION"], "src_problem_id": _s(r["SPRID"]), "src_approx_date": _s(r["APROXONSETDATE"]),
            "include_flag": "Y" if sn else "N", "exclude_reason": "" if sn else "no SNOMED code - Notesfield SURGICALHISTORY"})
    for m in (m for m in ehr["MEDICATE"] if m["PID"] in people and m["XID"] == CURRENT_XID):
        concept = "RxNorm_ID" if m["RXNORMIDENTIFIER"] else ""
        out["EHR_S02_medications"].append(person(m["PID"]) | audit(m) | {
            "Medication Name": _s(m["DESCRIPTION"]), "Medication ID": _s(m["RXNORMIDENTIFIER"]), "Concept Type": concept,
            "Sig": _s(m["INSTRUCTIONS"] or m["DOSESTRING"]), "Start Date": _d(m["STARTDATE"]), "Status": "1",
            "Note": _s(m["COMMENTS"]), "Extraction Date": stamp, "src_medication_id": _s(m["MID"]),
            "src_med_category": _s(m["MEDCATEGORY"]), "include_flag": "Y" if concept else "N",
            "exclude_reason": "" if concept else "uncoded - Notesfield MEDICATIONLIST"})
    for a in (a for a in ehr["ALLERGY"] if a["PID"] in people and a["XID"] == CURRENT_XID):
        ndc = f"{a['NDCLABPROD']}{a['NDCPACKAGE']}" if a["NDCLABPROD"] and a["NDCPACKAGE"] else ""
        out["EHR_S03_allergies"].append(person(a["PID"]) | audit(a) | {
            "Allergy Code": ndc, "Allergy Concept Type": "NDC" if ndc else "", "Allergy Name": _s(a["NAME"]),
            "Onset Date": _d(a["ONSETDATE"]), "Allergy Status": "1", "Notes": _s(a["DESCRIPTION"]), "Extraction Date": stamp,
            "src_allergy_id": _s(a["AID"]), "src_allergy_class": _s(a["ALLCLASS"]), "src_snomed": _s(a["SNOMED"]),
            "src_reaction_flags": "Rash" if a["RASH"] == "Y" else "", "include_flag": "Y" if ndc else "N",
            "exclude_reason": "" if ndc else "non-drug or uncoded - Notesfield ALLERGY"})
    for i in (i for i in ehr["IMMUNIZATION"] if i["PID"] in people and i["INACTIVE"] == "0" and i["FILEDINERROR"] != "Y"):
        out["EHR_S04_immunizations"].append(person(i["PID"]) | audit({**i, "PUBUSER": i["SIGNEDBYPVID"]}) | {
            "Genus ID": _s(i["CVXCODE"]), "Genus Name": _s(i["VACCINENAME"]), "Concept Type": "CVX" if i["CVXCODE"] else "",
            "Administered Date": _d(i["ADMINISTEREDDATE"]), "Vaccinator": users.get(i["ADMINISTEREDBYPVID"], ""),
            "Lot Number": _s(i["LOTNUMBER"]), "Extraction Date": stamp, "Amount": _s(i["ADMINISTEREDDOSE"]),
            "Units": _s(i["ADMINISTEREDDOSEUNITS"]), "src_immunization_id": _s(i["IMMUNIZATIONID"]),
            "src_historical": i["HISTORICAL"], "src_signed": i["SIGNED"], "src_signed_date": _d(i["SIGNEDDATE"]),
            "src_was_given": i["WASGIVEN"], "include_flag": "Y" if i["CVXCODE"] and i["WASGIVEN"] != "N" else "N"})
    obs = [o for o in ehr["OBS"] if o["PID"] in people and o["XID"] == CURRENT_XID and o["CHANGE"] not in (10, 11, 12)]
    vitals = {"WEIGHT": "Weight", "HEIGHT": "Height", "BMI": "BMI", "PULSE RATE": "Pulse Rate"}
    pressure: dict[tuple, dict[str, dict]] = {}
    for o in obs:
        name = heads[o["HDID"]]["NAME"]
        if name in vitals:
            out["EHR_S05_vitals_A"].append(_vital(person(o["PID"]) | audit(o), vitals[name], o["OBSVALUE"],
                                                  heads[o["HDID"]]["UNIT"], o, name))
        elif name in ("BP SYSTOLIC", "BP DIASTOLIC"):
            pressure.setdefault((o["PID"], o["SDID"], o["OBSDATE"]), {})[name] = o
        elif name == "SMOK STATUS" and (o["OBSVALUE"] or "").strip():
            label = heads[o["HDID"]]["DESCRIPTION"] or name
            out["EHR_S06_social_history_A"].append(person(o["PID"]) | {
                "Section Name": "SOCIALHISTORY", "Notes": f"{label}: {o['OBSVALUE'].strip()}", "Note Date": _d(o["OBSDATE"]),
                "src_obs_name": name, "src_obs_id": _s(o["OBSID"])})
    for parts in pressure.values():
        first = min(parts.values(), key=lambda o: o["OBSID"])
        value = f"{_s(parts.get('BP SYSTOLIC', {}).get('OBSVALUE'))}/{_s(parts.get('BP DIASTOLIC', {}).get('OBSVALUE'))}"
        out["EHR_S05_vitals_A"].append(_vital(person(first["PID"]) | audit(first), "Blood Pressure", value, "mmHg", first,
                                              "BP SYSTOLIC + BP DIASTOLIC"))
    for f in (f for f in ehr["FAMILYHEALTHHISTORY"] if f["PID"] in people and f["FILEDINERROR"] != "Y"):
        relation = next((r["RELATION"] for r in ehr["FHXRELATIONSHIP"] if r["FHXRELATIONSHIPID"] == f["FHXRELATIONSHIPID"]), "")
        text = f"{relation}: {f['DESCRIPTION']}" + (f" - {f['FHXCOMMENTS']}" if f["FHXCOMMENTS"] else "")
        out["EHR_S07_family_history"].append(person(f["PID"]) | {
            "Section Name": "FAMILYHISTORY", "Notes": ("(inactive) " if f["INACTIVE"] == "Y" else "") + text,
            "Note Date": _d(f["SIGNEDDATE"]), "src_table": "FAMILYHEALTHHISTORY", "src_id": _s(f["FAMILYHEALTHHISTORYID"])})
    types = {t["DTID"]: t["DESCRIPTION"] for t in ehr["DOCTYPES"]}
    for d in (d for d in ehr["DOCUMENT"] if d["PID"] in people):
        kind = types.get(d["DOCTYPE"], "")
        category = "Encounter Document - Progress Note" if kind == "Office Visit" else "UNMAPPED"
        when = EPOCH_1960 + timedelta(microseconds=d["CLINICALDATE"])
        out["EHR_S09_documents_index"].append(person(d["PID"]) | {
            "Department": places.get(d["LOCOFCARE"], ""), "Document Date/Time": when.strftime("%m/%d/%Y %H:%M"),
            "Document Category": "" if category == "UNMAPPED" else category,
            "Internal Notes/Description": f"{kind} - {d['SUMMARY']}" if d["SUMMARY"] else kind,
            "Notes": users.get(d["USRID"], ""), "Deleted Y/N": "N", "src_document_id": _s(d["SDID"]), "src_doc_type": kind,
            "src_category": category, "src_status": _s(d["STATUS"]), "src_mimetype": _s(d["MIMETYPE"]),
            "src_location_id": _s(d["LOCOFCARE"]), "src_addenda": "0", "src_signed_by": users.get(d["PUBUSER"], ""),
            "src_final_signature": _s(d["FINALSIGN"]), "src_origin": _s(d["ORIGIN"]), "src_confidentiality": _s(d["CONFTYPE"]),
            "src_visible_doc_id": _s(d["VISDOCID"]), "src_db_created": _dt(d["DB_CREATE_DATE"], server_now),
            "src_db_updated": _dt(d["DB_UPDATED_DATE"], server_now), "practice_owned": "UNCONFIRMED",
            "include_flag": "Y" if d["STATUS"] == "S" and category != "UNMAPPED" else "N"})
    for key, words in (("EHR_S05_vitals_B", VITALS_LOOKUP), ("EHR_S06_social_history_B", SOCIAL_LOOKUP)):
        for h in sorted(ehr["OBSHEAD"], key=lambda h: h["NAME"]):
            if any(w in f"{h['NAME']} {h['DESCRIPTION'] or ''}".upper() for w in words):
                out[key].append({c: _s(h[c]) for c in EHR_OUTPUT_COLUMNS[key]})
    return {key: (EHR_OUTPUT_COLUMNS[key], [[row.get(c, "") for c in EHR_OUTPUT_COLUMNS[key]] for row in rows])
            for key, rows in out.items()}


def _vital(base: dict[str, str], vital: str, value: str, unit: str | None, obs: dict, name: str) -> dict[str, str]:
    numeric = all(part.replace(".", "", 1).isdigit() for part in value.split("/")) if value else False
    return base | {"Vital Name": vital, "Value": value, "Units": _s(unit), "Date Recorded": _d(obs["OBSDATE"]),
                   "Time Recorded": obs["OBSDATE"].strftime("%H:%M") if obs["OBSDATE"] else "", "src_obs_name": name,
                   "src_obs_id": _s(obs["OBSID"]), "include_flag": "Y" if numeric else "N",
                   "exclude_reason": "" if numeric else "value not numeric / BP half missing"}


def manifest_text(dataset: Dataset) -> str:
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\r\n")
    writer.writerow(attachments.COLUMNS)
    writer.writerows([d.row[c] for c in attachments.COLUMNS] for d in dataset.documents)
    return text.getvalue()


# ---- rendering (pure) ---------------------------------------------------------------------------------------------------

def mssql_create(table: str) -> str:
    columns = ", ".join(f"[{name}] {sql_type}" for name, sql_type in PM_COLUMNS[table])
    return f"CREATE TABLE [dbo].[{table}] ({columns}, PRIMARY KEY ([{PM_KEYS[table][0]}]))"


def mssql_insert(table: str, columns: Sequence[str]) -> str:
    names = ", ".join(f"[{c}]" for c in columns)
    return f"INSERT INTO [dbo].[{table}] ({names}) VALUES ({', '.join(['%s'] * len(columns))})"


def mssql_change(change: Change) -> tuple[str, list[Any]]:
    """One parameterised statement (python-tds '%s' markers); values travel only as parameters."""
    key = PM_KEYS[change.table]
    where = " AND ".join(f"[{k}] = %s" for k in key)
    if change.op == "insert":
        return mssql_insert(change.table, list(change.row)), list(change.row.values())
    if change.op == "delete":
        return f"DELETE FROM [dbo].[{change.table}] WHERE {where}", list(change.key)
    sets = ", ".join(f"[{c}] = %s" for c in change.changed)
    return f"UPDATE [dbo].[{change.table}] SET {sets} WHERE {where}", [change.row[c] for c in change.changed] + list(change.key)


def oracle_create(table: str) -> str:
    columns = ", ".join(f"{name} {sql_type}{' NOT NULL' if mandatory else ''}"
                        for name, sql_type, mandatory in EHR_COLUMNS[table])
    return f"CREATE TABLE {ORACLE_SCHEMA}.{table} ({columns})"


def _oracle_values(values: Iterable[Any], binds: list[Any]) -> list[str]:
    out = []
    for value in values:
        if value is SERVER_NOW:
            out.append("SYSDATE")
        else:
            binds.append(value)
            out.append(f":{len(binds)}")
    return out


def oracle_insert(table: str, row: Mapping[str, Any]) -> tuple[str, list[Any]]:
    binds: list[Any] = []
    values = _oracle_values(row.values(), binds)
    return f"INSERT INTO {ORACLE_SCHEMA}.{table} ({', '.join(row)}) VALUES ({', '.join(values)})", binds


def oracle_change(change: Change) -> tuple[str, list[Any]]:
    binds: list[Any] = []
    if change.op == "insert":
        return oracle_insert(change.table, change.row)
    if change.op == "update":
        sets = ", ".join(f"{c} = {v}" for c, v in zip(change.changed, _oracle_values(
            (change.row[c] for c in change.changed), binds), strict=True))
        head = f"UPDATE {ORACLE_SCHEMA}.{change.table} SET {sets}"
    else:
        head = f"DELETE FROM {ORACLE_SCHEMA}.{change.table}"
    where = " AND ".join(f"{k} = {v}" for k, v in zip(EHR_KEYS[change.table], _oracle_values(change.key, binds),
                                                         strict=True))
    return f"{head} WHERE {where}", binds


# ---- guards (pure) ------------------------------------------------------------------------------------------------------

def mssql_guard(database: str | None) -> None:
    if not isinstance(database, str) or not database.lower().startswith(MSSQL_TEST_PREFIX):
        raise GuardError("NOT_A_TEST_DATABASE")


def oracle_guard(user: str | None, database: str | None, tables: Iterable[str]) -> None:
    """The ML schema (the queries' schema) of an Express Edition database holding none but this generator's tables."""
    if not isinstance(user, str) or user.upper() != ORACLE_SCHEMA:
        raise GuardError("NOT_THE_TEST_SCHEMA")
    if not isinstance(database, str) or database.upper() not in ORACLE_TEST_DATABASES:
        raise GuardError("NOT_A_TEST_DATABASE")
    if {t.upper() for t in tables} - set(EHR_COLUMNS):
        raise GuardError("SCHEMA_NOT_EMPTY")


# ---- I/O ------------------------------------------------------------------------------------------------------------------

def _mssql_checked(conn: Any) -> Any:
    cur = conn.cursor()
    cur.execute(MSSQL_DB_NAME_SQL)
    row = cur.fetchone()
    mssql_guard(row[0] if row else None)
    return cur


def _oracle_checked(conn: Any) -> tuple[Any, list[str]]:
    cur = conn.cursor()
    cur.execute(ORACLE_WHO_SQL)
    who = cur.fetchone() or (None, None)
    cur.execute(ORACLE_TABLES_SQL)
    tables = [r[0] for r in cur.fetchall()]
    oracle_guard(who[0], who[1], tables)
    return cur, tables


def apply_pm(conn: Any, dataset: Dataset) -> None:
    """CREATE every PM stub table and INSERT the dataset's rows into an empty oregon_sync_test* database (autocommit
    connection, e.g. pytds.connect(..., autocommit=True)); GuardError before any write otherwise."""
    cur = _mssql_checked(conn)
    for table, columns in PM_COLUMNS.items():
        cur.execute(mssql_create(table))
        rows = dataset.pm.get(table, ())
        if rows:
            cur.executemany(mssql_insert(table, [c for c, _ in columns]), [tuple(r.values()) for r in rows])


def apply_pm_changes(conn: Any, before: Dataset, after: Dataset) -> int:
    """The difference between two datasets as UPDATE / DELETE / INSERT statements in the test database; returns the count."""
    cur = _mssql_checked(conn)
    found = changes(PM_KEYS, before.pm, after.pm)
    for change in found:
        cur.execute(*mssql_change(change))
    return len(found)


def drop_ehr(conn: Any) -> None:
    """Drops this generator's tables from the test schema (and nothing else); GuardError on any other database."""
    cur, tables = _oracle_checked(conn)
    for table in sorted({t.upper() for t in tables} & set(EHR_COLUMNS)):
        cur.execute(f"DROP TABLE {ORACLE_SCHEMA}.{table} PURGE")


def apply_ehr(conn: Any, dataset: Dataset) -> None:
    """(Re)creates the EHR tables in the ML schema of an XE database and INSERTs the dataset's rows, then commits."""
    drop_ehr(conn)
    cur = conn.cursor()
    for table in EHR_COLUMNS:
        cur.execute(oracle_create(table))
        for row in dataset.ehr.get(table, ()):
            cur.execute(*oracle_insert(table, row))
    conn.commit()


def apply_ehr_changes(conn: Any, before: Dataset, after: Dataset) -> int:
    cur, _ = _oracle_checked(conn)
    found = changes(EHR_KEYS, before.ehr, after.ehr)
    for change in found:
        cur.execute(*oracle_change(change))
    conn.commit()
    return len(found)


def write_attachments(root: Path, dataset: Dataset) -> Path:
    """The document drop: <root>/files/<file> for every document with content, <root>/metadata.csv (UTF-8, CRLF, the
    15 template columns). Returns the manifest path."""
    folder = root / "files"
    folder.mkdir(parents=True, exist_ok=True)
    for document in dataset.documents:
        if document.content is not None:
            (folder / document.row["FILE_NAME"]).write_bytes(document.content)
    manifest = root / "metadata.csv"
    manifest.write_text(manifest_text(dataset), encoding="utf-8", newline="")
    return manifest


# ---- command line ---------------------------------------------------------------------------------------------------------

def _password(variable: str) -> str:
    value = os.environ.get(variable, "")
    if not value:
        raise SystemExit(f"set {variable} first (the password is never taken from the command line)")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oregon_sync.tools.make_synthetic_source", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    drop = commands.add_parser("attachments", help="write the synthetic document drop")
    drop.add_argument("--out", type=Path, required=True)
    pm_cmd = commands.add_parser("pm", help="load (or, with --phase2, change) the synthetic PM database")
    pm_cmd.add_argument("--server", required=True)
    pm_cmd.add_argument("--port", type=int, default=1433)
    pm_cmd.add_argument("--user", required=True)
    pm_cmd.add_argument("--database", required=True, help=f"must start with {MSSQL_TEST_PREFIX}")
    ehr_cmd = commands.add_parser("ehr", help="load (or, with --phase2, change) the synthetic EHR schema (user ML on XE)")
    ehr_cmd.add_argument("--dsn", required=True, help="host:port/service of the Oracle XE test database")
    for sub in (drop, pm_cmd, ehr_cmd):
        sub.add_argument("--seed", type=int, default=1)
    for sub in (pm_cmd, ehr_cmd):
        sub.add_argument("--phase2", action="store_true", help="apply mutate() to a source loaded with the same seed")
    args = parser.parse_args(argv)
    dataset = build_dataset(args.seed)
    if args.command == "attachments":
        print(f"manifest written: {write_attachments(args.out, dataset)}")
        return 0
    try:
        if args.command == "pm":
            mssql_guard(args.database)          # refused before any connection; checked again on the server (DB_NAME())
            import pytds
            with pytds.connect(dsn=args.server, port=args.port, database=args.database, user=args.user,
                               password=_password("OREGON_SYNC_TEST_MSSQL_PASSWORD"), login_timeout=15, timeout=600,
                               autocommit=True) as conn:
                if args.phase2:
                    print(f"pm changes applied: {apply_pm_changes(conn, dataset, mutate(dataset))}")
                else:
                    apply_pm(conn, dataset)
                    print("pm source created")
        else:
            import oracledb
            with oracledb.connect(user=ORACLE_SCHEMA, password=_password("OREGON_SYNC_TEST_ORACLE_PASSWORD"),
                                  dsn=args.dsn) as conn:
                if args.phase2:
                    print(f"ehr changes applied: {apply_ehr_changes(conn, dataset, mutate(dataset))}")
                else:
                    apply_ehr(conn, dataset)
                    print("ehr source created")
    except GuardError as exc:
        print(f"refused: {exc.code} (only throwaway test databases)", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
