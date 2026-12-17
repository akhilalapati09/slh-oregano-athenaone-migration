"""End to end: the REAL agent handlers (REGISTRY, run_once, journal, uploader) wired to the REAL controller service (loop,
bootstrap, planner, stages, load builders, operator) through the controller's in-memory queue and object store fakes,
over a synthetic source (oregon_sync/tools/make_synthetic_source.py):

    Phase 1   start-run --phase migration (with the document manifest) -> L001 balanced, 3 attachment rejects
    Phase 2   mutate() -> the scheduled delta -> L002 = new patient (demographics + CRN), 1 updated appointment,
              1 cancellation, 1 problem row - nothing else; then sync-now -> a cycle that ends `empty`

NOT exercised here (no box, no SQL Server staging, no ETL): the staging load on the box (box.py / stage_schema.py, BULK
INSERT), the link SQL and etl/run_etl.py. They are replaced by StagingBox (keeps the agent's PM rows per table, delete by
patient then insert, as the loader does) and etl_export (a stand-in for the ETL's athena export built from those rows).
The stand-in fills 'Appointment Record Number 1' with the PM AppointmentsId - the OPEN decision for 50_out_views.sql; the
real export does not do that yet, and real appointment deltas stay unsafe until it does.

Two ways to run the same scenario:
  * test_harness_runs_the_scenario_on_dataset_sources - no database: PmSource / EhrSource stand-ins over the dataset
    (always runs; proves the wiring, the queue pumping and the assertions).
  * test_e2e_against_containers (marked docker) - the real PmSource on a SQL Server 2022 container and the real EhrSource
    (signed-off S00-S09 queries + changed_patients.sql) on an Oracle 11g XE container (schema ML). Skipped with a one-line
    reason unless every variable below is set and python-tds and oracledb are installed. It has NEVER been run.
      OREGON_SYNC_TEST_MSSQL_HOST / _PORT / _USER / _PASSWORD   a login that may CREATE DATABASE (a throwaway
                                                                oregon_sync_test_<hex> database is created and dropped)
      OREGON_SYNC_TEST_ORACLE_DSN / _PASSWORD                   host:port/XE and the password of user ML (dedicated test
                                                                schema; the generator refuses any other user/database)
      OREGON_SYNC_TEST_ORACLE_LIB_DIR (optional)                Oracle Instant Client folder: python-oracledb thin mode
                                                                needs 12.1+, so an 11g server needs thick mode
    py -m pytest oregon_sync/tests -q -m docker
Known limit of the docker run: the S01-S04 / S07 queries carry "Extraction Date" = SYSDATE, so Phase 1 and Phase 2 must
run on the same day (they do, seconds apart). Synthetic data only."""
from __future__ import annotations

import contextlib

import base64
import csv
import gzip
import hashlib
import importlib.util
import io
import json
import logging
import os
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from oregon_sync.agent.handlers import REGISTRY, AgentContext
from oregon_sync.agent.journal import Journal
from oregon_sync.agent.loop import Message as AgentMessage
from oregon_sync.agent.loop import run_once
from oregon_sync.agent.sources import pm
from oregon_sync.agent.uploader import Uploader
from oregon_sync.common import keys
from oregon_sync.common.protocol import encode
from oregon_sync.controller import loads, stages
from oregon_sync.controller import service as svc
from oregon_sync.controller.box import LoadCount
from oregon_sync.controller.items import Run
from oregon_sync.controller.operator import Operator
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, Clock, FakeObjects, FakeQueue, FakeState, Ids
from oregon_sync.tools import make_synthetic_source as gen

AGENT_NOW = datetime(2026, 11, 23, 20, 0)       # inside the agent's extraction window
WINDOW = (time(19, 0), time(6, 0))
TICK_S = 60
REVIEWER = "E2E Reviewer"
EXPECTED_REJECTS = {"rejected/DUPLICATE_DOCUMENT_ID": 1, "rejected/FILE_MISSING": 1, "rejected/ID_SCIENTIFIC_NOTATION": 1}
EXPECTED_DELTA = {"demographicsmatch.csv": 1, "clientrecordnumber.csv": 1, "appointment_future.csv": 1,
                  "appointment_cancel.csv": 1, "clinical/EHR_S01_problems.csv": 1}
DIRECT_OWNER = {"PatientProfile": "PatientProfileId", "PatientRace": "PatientProfileId",
                "PatientEthnicity": "PatientProfileId", "PatientRelationship": "PatientProfileId",
                "PatientInsurance": "PatientProfileId", "Appointments": "OwnerId", "PatientVisit": "PatientProfileId"}
CHILD_OF_VISIT = ("PatientVisitDiags", "PatientVisitProcs")
APPT_HEADER = ["Last Name", "DOB", "Department", "Provider Name", "Appointment Date", "Start Time",
               "Appointment Cancel Reason", "Client Record Number", "Appointment Record Number 1", "Appointment Note"]


# ---- the agent's AWS side, onto the controller's fakes -------------------------------------------------------------------

class CommandQueue:
    """The agent's Queue port over the controller's FakeQueue: every command the controller sent, in order, once; results
    go into the controller's result inbox."""

    def __init__(self, queue: FakeQueue):
        self._queue, self._next = queue, 0

    def receive(self, wait_s: int) -> list[AgentMessage]:
        if self._next >= len(self._queue.sent):
            return []
        self._next += 1
        return [AgentMessage(encode(self._queue.sent[self._next - 1]), f"cmd-{self._next}")]

    def delete(self, receipt: str) -> None:
        pass

    def extend(self, receipt: str, seconds: int) -> None:
        pass

    def send_result(self, body: str) -> None:
        self._queue.push(body)


class AgentS3:
    """The one S3 call the agent's Uploader makes, checked like S3 checks it (ChecksumSHA256), into the fake store."""

    def __init__(self, objects: FakeObjects):
        self._objects = objects

    def put_object(self, Bucket: str, Key: str, Body: Any, ChecksumSHA256: str, Metadata: dict) -> dict:
        data = Body.read()
        if Bucket != BUCKET or base64.b64encode(hashlib.sha256(data).digest()).decode() != ChecksumSHA256:
            raise ClientError({"Error": {"Code": "BadDigest"}}, "PutObject")
        self._objects.data[Key] = data
        return {}


def agent_context(pm_source: Any, ehr_source: Any, drop: Path, manifest: Path, objects: FakeObjects,
                  work_dir: Path) -> AgentContext:
    return AgentContext(client=CLIENT, pm=pm_source, ehr=ehr_source, attachments_root=drop, manifest_file=manifest,
                        uploader=Uploader(AgentS3(objects), BUCKET), work_dir=work_dir, window=WINDOW, now=lambda: AGENT_NOW)


# ---- the box and the ETL, replaced ------------------------------------------------------------------------------------------

def decode_cell(value: str) -> str | None:
    """The agent's PM text back to a value, as the staging loader does: \\N is NULL, one leading backslash is dropped."""
    if value == pm.NULL_TEXT:
        return None
    return value.removeprefix("\\")


def read_gz_csv(data: bytes) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(gzip.decompress(data).decode("utf-8"), newline="")))
    return rows[0], rows[1:]


class StagingBox:
    """Stand-in for the staging database on the box: the batch's PM files from the object store, rows of the batch's
    patients deleted then inserted (shared tables upserted by key, reference tables replaced). EHR files are not staged
    (the load builders read them from the object store)."""

    def __init__(self, objects: FakeObjects):
        self._objects = objects
        self.tables: dict[str, dict[str, dict[str, str | None]]] = {t: {} for t in pm.PM_TABLES + pm.PM_REFERENCE}

    def ensure_running(self) -> None:
        pass

    def load_batch(self, client: str, run_id: str, batch_id: str, patient_profile_ids: Sequence[int],
                   include_reference: bool, expect_ehr: bool) -> dict[str, LoadCount]:
        def rows_of(name: str) -> list[dict[str, str | None]]:
            header, rows = read_gz_csv(self._objects.read(keys.part_key(client, run_id, batch_id, "pm", f"{name}.csv.gz")))
            return [dict(zip(header, map(decode_cell, row), strict=True)) for row in rows]

        owned = {str(i) for i in patient_profile_ids}
        visits = {k for k, r in self.tables["PatientVisit"].items() if r["PatientProfileId"] in owned}
        for table in CHILD_OF_VISIT:
            self.tables[table] = {k: r for k, r in self.tables[table].items() if r["PatientVisitId"] not in visits}
        for table, owner in DIRECT_OWNER.items():
            self.tables[table] = {k: r for k, r in self.tables[table].items() if r[owner] not in owned}
        counts = {}
        for table in pm.PM_TABLES:
            rows = rows_of(table)
            self.tables[table].update({r[pm.PRIMARY_KEY[table]]: r for r in rows})
            counts[table] = LoadCount(len(rows), len(rows), 0)
        if include_reference:
            for table in pm.PM_REFERENCE:
                rows = rows_of(f"ref_{table}")
                self.tables[table] = {r[pm.REFERENCE_KEY[table]]: r for r in rows}
        return counts


def _us_date(value: str | None) -> str:
    return datetime.fromisoformat(value).strftime("%m/%d/%Y") if value else ""


def etl_export(tables: Mapping[str, Mapping[str, Mapping[str, str | None]]], today: date) -> dict[str, tuple[list, list]]:
    """Stand-in for the ETL's athena export (etl/run_etl.py 55_export) from the staged PM rows: the inclusion rule of
    30_xform_patient.sql (PatientId present, status not Obsolete*, pstatus not O) and one file per PM_FILES name."""
    status = {k: r["Description"] or "" for k, r in tables["MedLists"].items()}
    names = {k: r["ListName"] or "" for k, r in tables["DoctorFacility"].items()}
    people = {k: r for k, r in tables["PatientProfile"].items()
              if r["PatientId"] and (r["pstatus"] or "A") != "O"
              and not status.get(r["PatientStatusMId"], "").startswith("Obsolete")}
    ordered = sorted(people.values(), key=lambda r: r["PatientId"])
    demographics = [["Legacy Patient ID", r["PatientId"], r["Last"], r["First"], r["Middle"] or "", _us_date(r["Birthdate"]),
                     r["Address1"] or "", r["City"] or ""] for r in ordered]
    insurance = sorted([people[r["PatientProfileId"]]["PatientId"], {"1": "Primary", "2": "Secondary"}.get(r["OrderForClaims"],
                        "Other"), r["InsuredId"] or ""] for r in tables["PatientInsurance"].values()
                       if r["PatientProfileId"] in people and r["Inactive"] == "0")
    future, history = [], []
    for appt in sorted(tables["Appointments"].values(), key=lambda r: int(r["AppointmentsId"])):
        if appt["ApptKind"] != "1" or appt["OwnerId"] not in people:
            continue
        owner, start = people[appt["OwnerId"]], datetime.fromisoformat(appt["ApptStart"])
        row = [owner["Last"], _us_date(owner["Birthdate"]), names.get(appt["FacilityId"], ""), names.get(appt["DoctorId"], ""),
               start.strftime("%m/%d/%Y"), start.strftime("%H:%M"), "", owner["PatientId"], appt["AppointmentsId"],
               appt["Notes"] or ""]
        (future if start.date() >= today else history).append(row)
    codes: dict[str, dict[str, list[str]]] = {}
    for table, column, kind in (("PatientVisitDiags", "ICD10Code", "dx"), ("PatientVisitProcs", "CPTCode", "px")):
        for r in sorted(tables[table].values(), key=lambda r: int(r[pm.PRIMARY_KEY[table]])):
            codes.setdefault(r["PatientVisitId"], {}).setdefault(kind, []).append(r[column] or "")
    encounters = [[people[v["PatientProfileId"]]["PatientId"], k, _us_date(v["Visit"]), ";".join(codes.get(k, {}).get("dx", [])),
                   ";".join(codes.get(k, {}).get("px", []))]
                  for k, v in sorted(tables["PatientVisit"].items()) if v["PatientProfileId"] in people]
    return {
        "demographicsmatch": (["Record Number Category 1", "Client Record Number 1", "Last Name", "First Name", "Middle Name",
                               "DOB", "Address 1", "City"], demographics),
        "patientinsurance": (["Client Record Number 1", "Insurance Type", "Insurance Member ID"], insurance),
        "appointment_future": (APPT_HEADER, future),
        "appointment_history": (APPT_HEADER, history),
        "encounter_history": (["Client Record Number", "Encounter ID", "Encounter Date", "Diagnosis Codes", "Procedure Codes"],
                              encounters),
        "clientrecordnumber": (["Record Number Category", "Client Record Number"],
                               [["Legacy Patient ID", r["PatientId"]] for r in ordered]),
        "provider_worksheet": (["Provider Name", "Type"], [[r["ListName"] or "", r["Type"] or ""]
                                                          for _, r in sorted(tables["DoctorFacility"].items())]),
    }


def csv_bytes(header: Sequence[str], rows: Sequence[Sequence[str]]) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\r\n")   # the ETL export's dialect
    writer.writerow(header)
    writer.writerows(rows)
    return text.getvalue().encode("utf-8")


# ---- the harness ----------------------------------------------------------------------------------------------------------

class Harness:
    """One controller + one agent over the fakes; pump() alternates 'the agent answers everything queued' and one
    controller tick (the clock moves TICK_S per tick, so two runs never share a run id)."""

    def __init__(self, tmp: Path, dataset: gen.Dataset, pm_source: Any, ehr_source: Any):
        self.dataset = dataset
        self.state, self.queue, self.objects, self.clock = FakeState(), FakeQueue(), FakeObjects(), Clock()
        self.box = StagingBox(self.objects)
        ctx = stages.StageContext(self.state, self.objects, self.box, self.clock, CLIENT, BUCKET, logging.getLogger("e2e"))
        self.controller = svc.Controller(self.state, self.queue, self.objects, CLIENT, BUCKET, self.clock, Ids(),
                                         stages.registry(ctx), schedule_hours=24)
        self.operator = Operator(self.state, self.objects, CLIENT, self.clock)
        drop = tmp / "drop"
        self.manifest = gen.write_attachments(drop, dataset)
        self.manifest_sha256 = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        self.commands = CommandQueue(self.queue)
        self.journal = Journal(tmp / "journal.jsonl")
        self.agent = agent_context(pm_source, ehr_source, drop, self.manifest, self.objects, tmp / "work")

    def run(self) -> Run:
        return self.state.runs[self.state.active]

    def drain_agent(self) -> int:
        handled = 0
        while (outcome := run_once(self.commands, self.journal, self.agent, REGISTRY, heartbeat_s=3600)) != "idle":
            assert outcome in ("done", "replayed"), outcome
            handled += 1
        return handled

    def pump(self, until: Collection[str], ticks: int = 80) -> Run:
        for _ in range(ticks):
            self.drain_agent()
            self.clock.t += TICK_S
            assert self.controller.tick() is None
            if self.state.active is not None and self.run().status in until:
                return self.run()
        raise AssertionError(f"run {self.run().run_id} is {self.run().status}, expected one of {sorted(until)}")

    def etl(self, etl_run: int) -> None:
        """The operator's ETL step: the stand-in export into <client>/extracts/run_N/, then etl-done."""
        prefix = loads.export_prefix(CLIENT, etl_run)
        for name, (header, rows) in etl_export(self.box.tables, self.dataset.today).items():
            self.objects.data[f"{prefix}{name}.csv"] = csv_bytes(header, rows)
        self.operator.etl_done(etl_run, None)

    def rows(self, load_id: str, name: str) -> list[dict[str, str]]:
        data = self.objects.data[loads.load_prefix(CLIENT, load_id) + name]
        return list(csv.DictReader(io.StringIO(data.decode("utf-8"), newline="")))

    def reconciliation(self, load_id: str) -> dict:
        return json.loads(self.objects.data[loads.load_prefix(CLIENT, load_id) + loads.RECONCILIATION])


def scenario(h: Harness, apply_changes: Callable[[gen.Dataset, gen.Dataset], None]) -> dict[str, set[str]]:
    """The whole scenario; returns the Extraction Date values of L001's S01 rows and of the delta's S01 extract."""
    ds, roles = h.dataset, h.dataset.roles
    pid = {r["PatientProfileId"]: r["PatientId"] for r in ds.pm["PatientProfile"]}

    # ---- Phase 1: the migration load L001
    migration = h.controller.start_run(h.manifest_sha256, "migration")
    h.pump({"building"})
    h.etl(1)
    run = h.pump({"awaiting_approval"})
    assert run.run_id == migration.run_id and run.load_id == "L001"
    load, recon = h.state.loads["L001"], h.reconciliation("L001")
    assert recon["balanced"] is True and load.balanced is True
    assert recon["documents"]["not_uploaded"] == EXPECTED_REJECTS and load.files["documents.csv"] == 3
    assert recon["population"]["exported"] == 10
    assert recon["population"]["excluded_by"] == {"no_patient_id": 1, "not_included": 1, "dropped_by_etl": 0}
    assert load.files["clinical/EHR_S01_problems.csv"] == 3
    people = {r["First Name"]: r for r in h.rows("L001", "demographicsmatch.csv")}
    assert people["Zoë"]["Middle Name"] == "" and people["EVE"]["Address 1"] == "\\TEST\\SUITE 5"
    assert people["FAY"]["Address 1"] == 'TEST "QUOTED" HOUSE' and people["DAN"]["Address 1"] == "1 TEST ST, APT 2"
    notes = {r["Appointment Note"] for r in h.rows("L001", "appointment_future.csv") + h.rows("L001", "appointment_history.csv")}
    assert "LINE ONE\r\nLINE TWO" in notes and gen.LONG_NOTE in notes
    assert h.operator.approve_load("L001", REVIEWER) == len(load.files)
    assert h.run().status == "delivered" and h.state.marks["migration_done"] == migration.run_id

    # ---- the source changes; the scheduler starts the first delta on the next tick (no delta run yet)
    after = gen.mutate(ds)
    apply_changes(ds, after)
    delta = h.pump({"building"})
    assert delta.phase == "delta" and delta.run_id != migration.run_id
    assert (delta.touched["patients"], delta.touched["new"], delta.touched["unknown_ehr_ids"]) == (4, 1, 0)
    h.etl(2)
    run = h.pump({"awaiting_approval"})
    load = h.state.loads[run.load_id]
    assert run.load_id == "L002" and load.files == EXPECTED_DELTA and load.balanced is True
    new_id = next(r["PatientId"] for r in after.pm["PatientProfile"] if r["PatientProfileId"] == roles["new_patient"])
    assert roles["new_patient"] not in pid
    assert [r["Client Record Number 1"] for r in h.rows("L002", "demographicsmatch.csv")] == [new_id]
    assert [(r["Record Number Category"], r["Client Record Number"]) for r in h.rows("L002", "clientrecordnumber.csv")] == [
        ("Legacy Patient ID", new_id)]
    moved = next(a for a in after.pm["Appointments"] if a["AppointmentsId"] == roles["rescheduled_appointment"])
    assert [(r["Appointment Record Number 1"], r["Appointment Date"], r["Start Time"])
            for r in h.rows("L002", "appointment_future.csv")] == [
        (str(moved["AppointmentsId"]), moved["ApptStart"].strftime("%m/%d/%Y"), moved["ApptStart"].strftime("%H:%M"))]
    cancelled = h.rows("L002", "appointment_cancel.csv")
    assert [(r["Appointment Record Number 1"], r["Appointment Cancel Reason"]) for r in cancelled] == [
        (str(roles["deleted_appointment"]), "deleted in source")]
    assert [r["src_problem_id"] for r in h.rows("L002", "clinical/EHR_S01_problems.csv")] == [str(roles["edited_problem"])]
    clinical = h.reconciliation("L002")["clinical"]   # patient 1 re-extracted (touched by PM): its rows are unchanged
    assert (clinical["EHR_S01_problems"]["changed"], clinical["EHR_S01_problems"]["unchanged"]) == (1, 2)
    assert (clinical["EHR_S02_medications"]["unchanged"], clinical["EHR_S02_medications"]["sent"]) == (1, 0)
    extracted = {"L001": {r["Extraction Date"] for r in h.rows("L001", "clinical/EHR_S01_problems.csv")},
                 "delta": {row[header.index("Extraction Date")] for key in h.objects.keys(f"{CLIENT}/sync/{delta.run_id}/")
                           if key.endswith("/ehr/EHR_S01_problems.csv.gz")
                           for header, rows in [read_gz_csv(h.objects.data[key])] for row in rows}}
    h.operator.approve_load("L002", REVIEWER)
    assert h.run().status == "delivered" and h.state.marks["last_load"] == "L002"

    # ---- sync-now with nothing new: the cycle ends empty (the 1 h watermark overlap may re-touch the edited chart: then
    # its rows are extracted again, staged, exported, and the delta load finds nothing to send)
    h.operator.sync_now()
    run = h.pump({"empty", "building"})
    assert run.run_id != delta.run_id and run.phase == "delta"
    if run.status == "building":
        assert run.touched["new"] == 0 and run.touched["from_pm"] == 0
        h.etl(3)
        run = h.pump({"empty"})
        assert h.state.loads[run.load_id].status == "empty" and h.state.loads[run.load_id].files == {}
    assert run.status == "empty"
    return extracted


# ---- PmSource / EhrSource stand-ins over a dataset (no database) ----------------------------------------------------------

def _write_gz(path: Path, header: Sequence[str], rows: Sequence[Sequence[Any]], line_end: str = "\n") -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = io.StringIO()
    writer = csv.writer(text, lineterminator=line_end)
    writer.writerow(header)
    writer.writerows(rows)
    path.write_bytes(gzip.compress(text.getvalue().encode("utf-8"), mtime=0))
    return len(rows)


class DatasetPm:
    """The files the real PmSource writes (pm.csv_value text, pm.row_fingerprint snapshots, rows chosen like its
    PATIENT_KEY statements - make_synthetic_source.owner_pairs), from a dataset instead of SQL Server."""

    def __init__(self, dataset: gen.Dataset):
        self.dataset = dataset

    def _columns(self, table: str) -> list[str]:
        return [c for c, _ in gen.PM_COLUMNS[table]]

    def list_patients(self) -> list[pm.PatientRef]:
        status = {m["MedListsId"]: m["Description"] or "" for m in self.dataset.pm["MedLists"]}
        return [pm.PatientRef(r["PatientProfileId"], r["PatientId"], (r["pstatus"] or "A") != "O"
                              and not status.get(r["PatientStatusMId"], "").startswith("Obsolete"))
                for r in sorted(self.dataset.pm["PatientProfile"], key=lambda r: r["PatientProfileId"])]

    def extract(self, patient_ids: Sequence[int], out_dir: Path) -> dict[str, int]:
        wanted, counts = set(patient_ids), {}
        for table in pm.PM_TABLES:
            owned = {k for k, owner in gen.owner_pairs(self.dataset.pm, table) if owner in wanted}
            key = pm.PRIMARY_KEY[table]
            rows = sorted((r for r in self.dataset.pm[table] if r[key] in owned), key=lambda r: r[key])
            counts[table] = _write_gz(out_dir / f"{table}.csv.gz", self._columns(table),
                                      [[pm.csv_value(v) for v in r.values()] for r in rows])
        return counts

    def extract_reference(self, out_dir: Path) -> dict[str, int]:
        counts = {table: _write_gz(out_dir / f"{table}.csv.gz", self._columns(table),
                                   [[pm.csv_value(v) for v in r.values()] for r in self.dataset.pm[table]])
                  for table in pm.PM_REFERENCE}
        schema = [[table, name, str(n), sql_type.split("(")[0].split()[0], pm.NULL_TEXT, pm.NULL_TEXT, pm.NULL_TEXT,
                   pm.NULL_TEXT, "NO" if "NOT NULL" in sql_type else "YES"]
                  for table in pm.COLUMNS_TABLES for n, (name, sql_type) in enumerate(gen.PM_COLUMNS[table], start=1)]
        counts[pm.COLUMNS_FILE] = _write_gz(out_dir / f"{pm.COLUMNS_FILE}.csv.gz", pm.COLUMNS_HEADER, schema)
        return counts

    def snapshot(self, out_dir: Path) -> dict[str, int]:
        counts = {}
        for table in pm.PM_TABLES:
            rows = {r[pm.PRIMARY_KEY[table]]: r for r in self.dataset.pm[table]}
            lines = [[pm.csv_value(k), pm.csv_value(owner), pm.row_fingerprint(rows[k].values())]
                     for k, owner in gen.owner_pairs(self.dataset.pm, table)]
            counts[table] = _write_gz(out_dir / f"{table}.snapshot.csv.gz", pm.SNAPSHOT_HEADER, lines)
        return counts


class DatasetEhr:
    """EhrSource stand-in: every S00-S09 output with the signed-off headers (make_synthetic_source.ehr_outputs) in the
    runner's CSV dialect (CRLF; header-only files for empty outputs), server time from a settable clock, changed_patients
    from the rows' DB dates (SERVER_NOW = when apply() ran)."""

    def __init__(self, dataset: gen.Dataset, now: datetime):
        self.dataset, self.now, self.changed_at = dataset, now, now

    def apply(self, after: gen.Dataset) -> None:
        self.dataset, self.changed_at = after, self.now

    def _stamp(self, value: Any) -> datetime:
        return self.changed_at if value is gen.SERVER_NOW else value

    def limits(self, call_timeout_ms: int, max_attempts: int, total_s: float):
        return contextlib.nullcontext(self)                  # time limits are covered in test_clinical_extract / handlers

    def server_time(self) -> str:
        return self.now.strftime("%Y-%m-%dT%H:%M:%S")

    def changed_patients(self, since: str) -> list[str]:
        start = datetime.strptime(since, "%Y-%m-%dT%H:%M:%S")
        charts = {e["INTERNALID"]: e["EXTERNALID"] for e in self.dataset.ehr["EXTID"] if e["EXTERNALSPACE"] == gen.PM_SPACE}
        pids = {r["PID"] for table in gen.EHR_COLUMNS for r in self.dataset.ehr[table] if "PID" in r
                and max(self._stamp(r["DB_CREATE_DATE"]), self._stamp(r["DB_UPDATED_DATE"])) >= start}
        return sorted({charts[p] for p in pids if p in charts})

    def extract(self, pm_patient_ids: Sequence[str], out_dir: Path, segments: Sequence[str] = ()) -> dict[str, int]:
        outputs = gen.ehr_outputs(self.dataset, pm_patient_ids, self.changed_at)
        return {key: _write_gz(out_dir / f"{key}.csv.gz", header, rows, "\r\n") for key, (header, rows) in outputs.items()}

def test_harness_runs_the_scenario_on_dataset_sources(tmp_path):
    ds = gen.build_dataset(1)
    ehr = DatasetEhr(ds, datetime(2026, 11, 23, 19, 30))
    h = Harness(tmp_path, ds, DatasetPm(ds), ehr)

    def apply_changes(before: gen.Dataset, after: gen.Dataset) -> None:
        h.agent.pm.dataset = after
        ehr.now += timedelta(days=1)    # the EHR server clock moved on since the migration's watermark
        ehr.apply(after)

    extracted = scenario(h, apply_changes)
    assert h.drain_agent() == 0 and not h.queue.inbox
    # the delta extract ran on a later day: Extraction Date differs, yet the unchanged rows were not re-sent (scenario)
    assert extracted == {"L001": {"11/23/2026"}, "delta": {"11/24/2026"}}


def test_staging_box_replaces_a_patient_rows_and_keeps_the_others(tmp_path):
    objects = FakeObjects()
    ds = gen.build_dataset(1)
    source, box = DatasetPm(ds), StagingBox(objects)
    for batch, ids, folder in (("B0001", [r["PatientProfileId"] for r in ds.pm["PatientProfile"]], "all"),
                               ("B0002", [ds.roles["shared_guarantor_b"]], "one")):
        source.extract(ids, tmp_path / folder)
        for table in pm.PM_TABLES:
            objects.data[keys.part_key(CLIENT, "R1", batch, "pm", f"{table}.csv.gz")] = \
                (tmp_path / folder / f"{table}.csv.gz").read_bytes()
    box.load_batch(CLIENT, "R1", "B0001", [r["PatientProfileId"] for r in ds.pm["PatientProfile"]], False, True)
    before = {t: dict(rows) for t, rows in box.tables.items()}
    box.load_batch(CLIENT, "R1", "B0002", [ds.roles["shared_guarantor_b"]], False, True)
    assert box.tables == before
    assert box.tables["PatientProfile"][str(ds.roles["no_patient_id"])]["PatientId"] is None
    assert box.tables["PatientProfile"][str(ds.roles["obsolete"])]["Middle"] == "Q"


# ---- the container run (docker) -------------------------------------------------------------------------------------------

MSSQL = {k: os.environ.get(f"OREGON_SYNC_TEST_MSSQL_{k}") for k in ("HOST", "PORT", "USER", "PASSWORD")}
ORACLE = {k: os.environ.get(f"OREGON_SYNC_TEST_ORACLE_{k}") for k in ("DSN", "PASSWORD")}


def docker_skip_reason(mssql: Mapping[str, str | None] = MSSQL, oracle: Mapping[str, str | None] = ORACLE,
                       has_module: Callable[[str], bool] = lambda m: importlib.util.find_spec(m) is not None) -> str | None:
    missing = [f"OREGON_SYNC_TEST_MSSQL_{k}" for k, v in mssql.items() if not v]
    missing += [f"OREGON_SYNC_TEST_ORACLE_{k}" for k, v in oracle.items() if not v]
    if missing:
        return "not set: " + ", ".join(missing)
    for module, package in (("pytds", "python-tds"), ("oracledb", "oracledb")):
        if not has_module(module):
            return f"{package} not installed"
    return None


def test_docker_skip_reason_names_what_is_missing():
    full = {"HOST": "h", "PORT": "1", "USER": "u", "PASSWORD": "p"}
    assert docker_skip_reason(full, {"DSN": "d", "PASSWORD": "p"}, lambda m: True) is None
    assert docker_skip_reason(full, {"DSN": None, "PASSWORD": "p"}, lambda m: True) == "not set: OREGON_SYNC_TEST_ORACLE_DSN"
    assert docker_skip_reason(full, {"DSN": "d", "PASSWORD": "p"}, lambda m: m != "oracledb") == "oracledb not installed"


def _mssql(database: str) -> Any:
    import pytds
    return pytds.connect(dsn=MSSQL["HOST"], port=int(MSSQL["PORT"]), database=database, user=MSSQL["USER"],
                         password=MSSQL["PASSWORD"], login_timeout=pm.LOGIN_TIMEOUT_S, timeout=pm.QUERY_TIMEOUT_S,
                         autocommit=True)


def _oracle() -> Any:
    import oracledb
    lib = os.environ.get("OREGON_SYNC_TEST_ORACLE_LIB_DIR")
    if lib and oracledb.is_thin_mode():
        oracledb.init_oracle_client(lib_dir=lib)
    return oracledb.connect(user=gen.ORACLE_SCHEMA, password=ORACLE["PASSWORD"], dsn=ORACLE["DSN"])


@dataclass
class Containers:
    database: str
    oracle: Any


@pytest.fixture
def containers():
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    ds = gen.build_dataset(7)
    database = f"{gen.MSSQL_TEST_PREFIX}_{uuid.uuid4().hex[:12]}"
    with _mssql("master") as conn, conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE [{database}]")
    oracle = _oracle()
    try:
        with _mssql(database) as conn:
            gen.apply_pm(conn, ds)
        gen.apply_ehr(oracle, ds)
        yield Containers(database, oracle)
    finally:
        gen.drop_ehr(oracle)
        oracle.close()
        with _mssql("master") as conn, conn.cursor() as cur:
            cur.execute(f"ALTER DATABASE [{database}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
            cur.execute(f"DROP DATABASE [{database}]")


@pytest.mark.docker
def test_e2e_against_containers(containers, tmp_path):
    from ehr_bridge import clinical_extract
    from oregon_sync.agent.sources.ehr import EhrSource
    from oregon_sync.agent.sources.pm import PmSource

    def ehr_connect(_user: str, _password: str, _config_dir: str | None) -> Any:
        con = _oracle()
        con.call_timeout = clinical_extract.CALL_TIMEOUT_MS
        con.cursor().execute("SET TRANSACTION READ ONLY")
        return con

    ds = gen.build_dataset(7)
    db = clinical_extract.Db("unused", connect=ehr_connect)
    h = Harness(tmp_path, ds, PmSource(lambda: _mssql(containers.database)), EhrSource(db))

    def apply_changes(before: gen.Dataset, after: gen.Dataset) -> None:
        with _mssql(containers.database) as conn:
            gen.apply_pm_changes(conn, before, after)
        gen.apply_ehr_changes(containers.oracle, before, after)

    try:
        scenario(h, apply_changes)
    finally:
        db.close()
