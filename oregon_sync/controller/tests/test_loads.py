"""Unit tests for oregon_sync/controller/loads.py: the Phase 1 load builder and FileSink over the in-memory fakes
(tests/fakes.py): PM files from the ETL export, clinical files concatenated over the batches, documents, hash manifests,
reconciliation.json and the Load item. Synthetic data only (TESTPATIENT, 01/15/1970); no network.
   py -m pytest oregon_sync/controller/tests/test_loads.py -q"""
from __future__ import annotations

import csv
import gzip
import io
import json
import logging
import tempfile

import pytest
from botocore.exceptions import ClientError

from oregon_sync.common import keys
from oregon_sync.controller import loads, row_hash
from oregon_sync.controller.items import Batch, Load, Run
from oregon_sync.controller.stages import StageContext
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, FakeBox, patients_csv_gz

RUN_ID = "R20261123120000"
LOAD = f"{CLIENT}/athena-loads/L001/"
EXPORT = f"{CLIENT}/extracts/run_7/"
COUNTS = {"PatientProfile": {"landed": 2, "loaded": 2, "nulled": 0}, "ehr_s01_problems": {"landed": 1, "loaded": 1, "nulled": 1}}
PROBLEMS = ["Record Number Category 1", "Client Record Number 1", "Last Name", "DOB", "Problem Code", "Extraction Date",
            "src_problem_id"]
VITALS_B = ["HDID", "NAME"]
APPT = ["Last Name", "DOB", "Department", "Provider Name", "Appointment Date", "Start Time", "Client Record Number",
        "Appointment Record Number 1"]
ATTACH = ["PM_PATIENT_ID", "PATIENT_LAST_NAME", "PATIENT_DOB", "DOCUMENT_ID", "FILE_NAME", "s3_key", "sha256", "status",
          "reason"]


def csv_bytes(header, rows) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return text.getvalue().encode("utf-8")


def gz(header, rows) -> bytes:
    return gzip.compress(csv_bytes(header, rows), mtime=0)


def read_csv(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(data.decode("utf-8"), newline="")))


RUN_PIDS = ["PMX900101", "PMX900102", "PMX900201", "PMX900202"]   # the PM PatientIds of put_batches' patients


def put_export(env, skip=(), pids=None, etl_run: int = 7) -> None:
    """ETL run 7's export, consistent with the run: demographicsmatch has one row per run patient (pids)."""
    pids = RUN_PIDS if pids is None else pids
    first = pids[0] if pids else None
    files = {
        "demographicsmatch": (["Last Name", "DOB", "Record Number Category 1", "Client Record Number 1"],
                              [["TESTPATIENT", "01/15/1970", "Legacy Patient ID", pid] for pid in pids]),
        "patientinsurance": (["Last Name", "Client Record Number 1", "Insurance Type"],
                             [["TESTPATIENT", first, "Primary"], ["TESTPATIENT", first, "Secondary"]] if first else []),
        "appointment_future": (APPT, [["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "12/01/2026", "09:00", "PMX900101", ""]]),
        "appointment_history": (APPT, [["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "01/15/2026", "09:00", "PMX900101", ""],
                                       ["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "01/15/2026", "09:00", "PMX900101", ""]]),
        "encounter_history": (["Client Record Number", "Encounter ID"], [["PMX900101", "7001"], ["PMX900102", "7002"]]),
        "provider_worksheet": (["PM Provider ID", "PM Name (crosswalk key)"], [["11", "DOC A"]]),
        "clientrecordnumber": (["Record Number Category", "Client Record Number"],
                               ([["Legacy Patient ID", first]] if first else []) + [["Legacy EHR ID", "TEST-0001"]]),
    }
    export = f"{CLIENT}/extracts/run_{etl_run}/"
    for name, (header, rows) in files.items():
        if name not in skip:
            env.objects.put(f"{export}{name}.csv", csv_bytes(header, rows))
    env.objects.put(f"{export}raw/patient.csv", csv_bytes(["x"], [["raw input, not delivered"]]))


def ehr_key(batch_id: str, name: str) -> str:
    return keys.part_key(CLIENT, RUN_ID, batch_id, "ehr", f"{name}.csv.gz")


def attach_key(batch_id: str) -> str:
    return keys.part_key(CLIENT, RUN_ID, batch_id, "attachments", "attachments.csv.gz")


def problem_rows(n: int, start: int, extracted: str = "11/23/2026") -> list[list[str]]:
    """n problems of the batch's two patients (PMX9<start+1> / PMX9<start+2>, alternating), ids 5000+start+i, extracted on
    `extracted` (the query's Extraction Date)."""
    return [["Legacy Patient ID", f"PMX9{start + 1 + i % 2:05d}", "TESTPATIENT", "01/15/1970", "1234", extracted,
             str(5000 + start + i)] for i in range(n)]


def put_patient_list(env, rows) -> None:
    env.objects.put(keys.part_key(CLIENT, RUN_ID, "run", "control", "patients.csv.gz"), patients_csv_gz(rows))


def put_batches(env, batches: int = 2) -> None:
    """Batch n holds profiles 900n01 and 900n02 (PM PatientId PMX900n01 / PMX900n02, all included)."""
    put_patient_list(env, [(900000 + 100 * n + i, f"PMX{900000 + 100 * n + i}", 1)
                           for n in range(1, batches + 1) for i in (1, 2)])
    for n in range(1, batches + 1):
        batch = Batch(RUN_ID, f"B{n:04d}", (900000 + 100 * n + 1, 900000 + 100 * n + 2), {"pm": "verified", "ehr": "verified"},
                      {}, {}, {}, 4, 1700000000.0 + n, 0, COUNTS)
        env.state.batch_map[(RUN_ID, batch.batch_id)] = batch
        env.objects.put(ehr_key(batch.batch_id, "EHR_S01_problems"), gz(PROBLEMS, problem_rows(n + 1, 100 * n)))
        env.objects.put(ehr_key(batch.batch_id, "EHR_S00_patient_scope"), gz(["Client Record Number 1"], [["PMX900101"]]))
        env.objects.put(ehr_key(batch.batch_id, "EHR_S05_vitals_B"), gz(VITALS_B, [["1", "WEIGHT"], ["2", "HEIGHT"]]))


def put_attachments(env) -> None:
    def row(doc: str, status: str, reason: str = "") -> list[str]:
        return ["PMX900101", "TESTPATIENT", "01/15/1970", doc, f"{doc}.pdf", f"{CLIENT}/sync/documents/ab/x.pdf" if
                status == "uploaded" else "", "ab" * 32 if status == "uploaded" else "", status, reason]

    env.objects.put(attach_key("B0001"), gz(ATTACH, [row("D1", "uploaded"), row("D2", "rejected", "FILE_MISSING"),
                                                     row("D3", "failed", "FILE_LOCKED")]))
    env.objects.put(attach_key("B0002"), gz(ATTACH, [row("D4", "uploaded"), row("D5", "rejected", "FILE_MISSING")]))


def building(etl_run: int | None = 7, load_id: str | None = "L001") -> Run:
    return Run(RUN_ID, "migration", "building", load_id, "2026-11-23T12:00:00Z", 9, etl_run=etl_run)


@pytest.fixture
def ctx(env):
    return StageContext(env.state, env.objects, FakeBox(), env.clock, CLIENT, BUCKET, logging.getLogger("test.loads"))


@pytest.fixture
def ready(env):
    put_export(env)
    put_batches(env)
    put_attachments(env)
    return building()


def manifest(env, name: str) -> list[str]:
    """The row lines of a manifest (after its #key= / #volatile= lines)."""
    lines = gzip.decompress(env.objects.data[f"{LOAD}_hashes/{name}.csv.gz"]).decode("ascii").splitlines()
    return [line for line in lines if not line.startswith("#")]


def reconciliation(env) -> dict:
    return json.loads(env.objects.data[LOAD + "reconciliation.json"])


# ---- the built load -------------------------------------------------------------------------------------------------------

def test_full_load_records_hash_for_every_exported_row(env, ctx, ready):
    load = loads.build_full_load(ctx, ready)
    for name in ("demographicsmatch", "patientinsurance", "appointment_future", "appointment_history", "encounter_history",
                 "clientrecordnumber"):
        data = env.objects.data[f"{LOAD}{name}.csv"]
        assert data == env.objects.data[f"{EXPORT}{name}.csv"]                  # delivered byte for byte
        body = read_csv(data)[1:]
        lines = manifest(env, name)
        assert len(lines) == len(body) == load.files[f"{name}.csv"], name
        assert {line.split(",")[1] for line in lines} == {row_hash.row_hash(r) for r in body}, name
    problems = read_csv(env.objects.data[LOAD + "clinical/EHR_S01_problems.csv"])[1:]
    stable = [r[:5] + r[6:] for r in problems]                                    # without the volatile Extraction Date
    assert {line.split(",")[1] for line in manifest(env, "EHR_S01_problems")} == {row_hash.row_hash(r) for r in stable}
    assert len(manifest(env, "documents")) == 2
    assert f"{LOAD}_hashes/provider_worksheet.csv.gz" not in env.objects.data           # worksheet: no hashes
    assert f"{LOAD}_hashes/EHR_S00_patient_scope.csv.gz" not in env.objects.data
    assert not any("raw" in k for k in env.objects.keys(LOAD))                          # raw input is not delivered


def test_reconciliation_counts_balance(env, ctx, ready):
    loads.build_full_load(ctx, ready)
    recon = reconciliation(env)
    assert (recon["load_id"], recon["run_id"], recon["etl_run"], recon["batches"], recon["patients"]) == (
        "L001", RUN_ID, 7, 2, 4)
    assert recon["balanced"] is True
    assert recon["clinical"]["EHR_S01_problems"] == {"rows_in": 5, "rows_out": 5, "batches": 2, "excluded_rows": 0}
    assert recon["clinical"]["EHR_S05_vitals_B"] == {"rows_in": 2, "rows_out": 2, "batches": 1, "excluded_rows": 0}
    assert recon["excluded"] == {"excluded_patients": 0, "excluded_clinical_rows": 0, "excluded_document_rows": 0}
    assert recon["documents"] == {"rows_in": 5, "uploaded": 2, "rows_out": 2, "excluded_rows": 0,
                                  "not_uploaded": {"failed/FILE_LOCKED": 1, "rejected/FILE_MISSING": 2}}
    assert recon["staging"] == {"PatientProfile": {"landed": 4, "loaded": 4, "nulled": 0},
                                "ehr_s01_problems": {"landed": 2, "loaded": 2, "nulled": 2}}
    demo = recon["files"]["demographicsmatch.csv"]
    assert demo == {"rows": 4, "manifest_rows": 4, "distinct_keys": 4, "duplicate_keys": 0, "key": ["Client Record Number 1"]}
    assert recon["files"]["provider_worksheet.csv"] == {"rows": 1, "hashed": False}
    assert recon["population"] == {
        "files": {"demographicsmatch.csv": {"in_run": 4, "not_in_run": 0},
                  "patientinsurance.csv": {"in_run": 2, "not_in_run": 0},
                  "clientrecordnumber.csv": {"in_run": 1, "not_in_run": 0, "other_category": 1}},
        "patients": 4, "exported": 4, "excluded": 0,
        "excluded_by": {"no_patient_id": 0, "not_included": 0, "dropped_by_etl": 0}, "unlisted": 0}
    text = json.dumps(recon)
    assert "TESTPATIENT" not in text and "PMX" not in text and "01/15/1970" not in text   # counts only


def test_reconciliation_is_not_balanced_when_rows_go_missing(env, ctx, ready, monkeypatch):
    real = loads._write_rows

    def lossy(writer, rows):                                    # a writer that silently drops the last row of each source
        return real(writer, list(rows)[:-1])

    monkeypatch.setattr(loads, "_write_rows", lossy)
    loads.build_full_load(ctx, ready)
    assert reconciliation(env)["balanced"] is False


def test_appointment_key_falls_back_to_the_composite_and_says_so(env, ctx, ready):
    loads.build_full_load(ctx, ready)
    history = reconciliation(env)["files"]["appointment_history.csv"]
    assert history["key"] == ["Client Record Number", "Appointment Date", "Start Time", "Provider Name", "Department"]
    assert history["note"] == row_hash.APPOINTMENT_NOTE
    assert (history["rows"], history["distinct_keys"], history["duplicate_keys"]) == (2, 1, 1)    # counted, not an error


def test_clinical_files_concatenate_every_batch_in_order_with_one_header(env, ctx, ready):
    load = loads.build_full_load(ctx, ready)
    rows = read_csv(env.objects.data[LOAD + "clinical/EHR_S01_problems.csv"])
    assert rows[0] == PROBLEMS and rows[1:] == problem_rows(2, 100) + problem_rows(3, 200)
    assert load.files["clinical/EHR_S01_problems.csv"] == 5
    assert read_csv(env.objects.data[LOAD + "clinical/EHR_S00_patient_scope.csv"])[1:] == [["PMX900101"]] * 2


def test_lookup_segments_are_taken_once_from_the_lowest_batch(env, ctx, ready):
    env.objects.put(ehr_key("B0002", "EHR_S05_vitals_B"), gz(VITALS_B, [["9", "CHANGED"]]))
    loads.build_full_load(ctx, ready)
    assert read_csv(env.objects.data[LOAD + "clinical/EHR_S05_vitals_B.csv"]) == [VITALS_B, ["1", "WEIGHT"], ["2", "HEIGHT"]]


def test_documents_keep_uploaded_rows_only_without_status_and_reason(env, ctx, ready):
    loads.build_full_load(ctx, ready)
    rows = read_csv(env.objects.data[LOAD + "documents.csv"])
    assert rows[0] == ATTACH[:-2] and [r[3] for r in rows[1:]] == ["D1", "D4"]


def test_a_run_without_attachments_has_no_documents_file(env, ctx):
    put_export(env)
    put_batches(env)
    load = loads.build_full_load(ctx, building())
    assert LOAD + "documents.csv" not in env.objects.data and "documents.csv" not in load.files
    assert reconciliation(env)["documents"] == {"rows_in": 0, "uploaded": 0, "rows_out": 0, "excluded_rows": 0,
                                                "not_uploaded": {}}


def test_load_item_awaits_approval_with_rows_per_file(env, ctx, ready):
    load = loads.build_full_load(ctx, ready)
    assert env.state.loads["L001"] == load
    assert (load.status, load.version, load.approved_by, load.run_id, load.balanced) == (
        "awaiting_approval", 0, None, RUN_ID, True)
    assert load.keys["demographicsmatch.csv"] == ("Client Record Number 1",)
    assert load.keys["appointment_history.csv"] == row_hash.APPOINTMENT_COMPOSITE
    assert load.keys["clinical/EHR_S01_problems.csv"] == ("src_problem_id",) and "provider_worksheet.csv" not in load.keys
    assert load.duplicate_keys["appointment_history.csv"] == 1 and load.duplicate_keys["demographicsmatch.csv"] == 0
    assert set(load.duplicate_keys) == set(load.keys)
    assert load.files["demographicsmatch.csv"] == 4 and load.files["documents.csv"] == 2
    assert "reconciliation.json" not in load.files and not any(n.startswith("_hashes/") for n in load.files)


# ---- refusals ---------------------------------------------------------------------------------------------------------------

def test_a_missing_export_file_is_refused_before_anything_is_written(env, ctx):
    put_export(env, skip=("encounter_history",))
    put_batches(env)
    with pytest.raises(loads.LoadError) as err:
        loads.build_full_load(ctx, building())
    assert (err.value.code, err.value.file) == ("EXPORT_FILE_MISSING", "encounter_history.csv")
    assert env.objects.keys(LOAD) == [] and env.state.loads == {}


def test_an_ehr_header_that_differs_between_batches_is_refused(env, ctx, ready):
    env.objects.put(ehr_key("B0002", "EHR_S01_problems"), gz(PROBLEMS[:-1] + ["src_other_id"], problem_rows(1, 200)))
    with pytest.raises(loads.LoadError) as err:
        loads.build_full_load(ctx, ready)
    assert (err.value.code, err.value.file) == ("EHR_HEADER_MISMATCH", "EHR_S01_problems")
    assert env.state.loads == {}


def test_an_unknown_ehr_output_is_refused(env, ctx, ready):
    env.objects.put(ehr_key("B0001", "EHR_S11_new_segment"), gz(["a"], [["1"]]))
    with pytest.raises(loads.LoadError) as err:
        loads.build_full_load(ctx, ready)
    assert (err.value.code, err.value.file) == ("EHR_SEGMENT_UNKNOWN", "EHR_S11_new_segment")


def test_a_run_without_etl_run_or_load_id_is_refused(ctx):
    for run in (building(etl_run=None), building(load_id=None)):
        with pytest.raises(loads.LoadError) as err:
            loads.build_full_load(ctx, run)
        assert err.value.code == "RUN_NOT_READY"


# ---- idempotence and hygiene ------------------------------------------------------------------------------------------------

def test_build_is_idempotent_across_a_crash(env, ctx, ready):
    real = env.objects.upload
    calls = {"n": 0}

    def dying(path, key):
        calls["n"] += 1
        if calls["n"] == 9:
            raise RuntimeError("killed")
        real(path, key)

    env.objects.upload = dying
    with pytest.raises(RuntimeError):
        loads.build_full_load(ctx, ready)                       # killed half way: some files written, no Load item
    assert env.state.loads == {} and env.objects.keys(LOAD)
    env.objects.upload = real
    first = loads.build_full_load(ctx, ready)
    snapshot = {k: v for k, v in env.objects.data.items() if k.startswith(LOAD)}
    again = loads.build_full_load(ctx, ready)                   # e.g. the run write after the build was lost
    assert {k: v for k, v in env.objects.data.items() if k.startswith(LOAD)} == snapshot
    assert again.files == first.files and (first.version, again.version) == (0, 1) and again.status == "awaiting_approval"


def test_an_approved_load_is_never_rebuilt(env, ctx, ready):
    env.state.loads["L001"] = Load("L001", "approved", {"demographicsmatch.csv": 4}, "Ops Reviewer", "2026-11-23T12:00:00Z", 3)
    assert loads.build_full_load(ctx, ready) == env.state.loads["L001"]
    assert env.objects.keys(LOAD) == []


def test_temp_files_are_removed_and_logs_carry_counts_only(env, ctx, ready, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with caplog.at_level("INFO", logger="test.loads"):
        loads.build_full_load(ctx, ready)
    assert list(tmp_path.iterdir()) == []
    assert "load_built run=R20261123120000 load=L001" in caplog.text and "balanced=True" in caplog.text
    assert "PMX" not in caplog.text and "TESTPATIENT" not in caplog.text


# ---- FileSink -----------------------------------------------------------------------------------------------------------------

def test_file_sink_writes_under_load_prefix_only(env, tmp_path):
    path = tmp_path / "f.csv"
    path.write_bytes(b"synthetic")
    sink = loads.FileSink(env.objects, CLIENT)
    sink.deliver("L001", {"demographicsmatch.csv": path, "clinical/EHR_S01_problems.csv": path})
    assert env.objects.keys(f"{CLIENT}/") == [LOAD + "clinical/EHR_S01_problems.csv", LOAD + "demographicsmatch.csv"]
    for bad in ("../L002/x.csv", "/abs.csv", "a/../../x.csv", "approved/x.csv", "a//b.csv", "", "x\\..\\y.csv", "sp ace.csv"):
        with pytest.raises(loads.LoadError) as err:
            sink.deliver("L001", {"ok.csv": path, bad: path})   # names checked before any upload
        assert err.value.code == "BAD_FILE_NAME"
    for bad_load in ("../L001", "L01", "L001/x"):
        with pytest.raises(ValueError):
            sink.deliver(bad_load, {"ok.csv": path})
    assert len(env.objects.keys(f"{CLIENT}/")) == 2


# ---- fix round 1: the run's population (I1) ------------------------------------------------------------------------------

def test_an_export_with_a_patient_outside_the_run_is_not_balanced(env, ctx):
    put_export(env, pids=RUN_PIDS + ["PMX999999"])          # e.g. an ETL run against the full restored PM database
    put_batches(env)
    load = loads.build_full_load(ctx, building())
    recon = reconciliation(env)
    assert recon["population"]["files"]["demographicsmatch.csv"] == {"in_run": 4, "not_in_run": 1}
    assert recon["balanced"] is False and load.balanced is False


def test_a_run_patient_missing_from_the_export_is_excluded_and_stays_balanced(env, ctx):
    put_export(env, pids=RUN_PIDS[:3])                      # PMX900202 dropped by an ETL rule
    put_batches(env)
    loads.build_full_load(ctx, building())
    population = reconciliation(env)["population"]
    assert (population["exported"], population["excluded"], population["excluded_by"]["dropped_by_etl"]) == (3, 1, 1)
    assert reconciliation(env)["balanced"] is True


def test_run_patients_without_a_patient_id_or_not_included_are_counted_excluded(env, ctx):
    put_batches(env)
    put_patient_list(env, [(900101, "PMX900101", 1), (900102, "", 0), (900201, "PMX900201", 0), (900202, "PMX900202", 1)])
    put_export(env, pids=["PMX900101", "PMX900202"])
    loads.build_full_load(ctx, building())
    population = reconciliation(env)["population"]
    assert population["excluded_by"] == {"no_patient_id": 1, "not_included": 1, "dropped_by_etl": 0}
    assert (population["exported"], population["excluded"], population["unlisted"]) == (2, 2, 0)
    assert reconciliation(env)["balanced"] is True


def test_a_batch_patient_missing_from_the_patient_list_is_unlisted_and_not_balanced(env, ctx):
    put_batches(env)
    put_patient_list(env, [(900101, "PMX900101", 1), (900102, "PMX900102", 1), (900201, "PMX900201", 1)])
    put_export(env, pids=RUN_PIDS[:3])
    loads.build_full_load(ctx, building())
    assert reconciliation(env)["population"]["unlisted"] == 1 and reconciliation(env)["balanced"] is False


def test_a_missing_patient_list_is_refused(env, ctx):
    put_export(env)
    put_batches(env)
    del env.objects.data[keys.part_key(CLIENT, RUN_ID, "run", "control", "patients.csv.gz")]
    with pytest.raises(loads.LoadError) as err:
        loads.build_full_load(ctx, building())
    assert (err.value.code, err.value.file) == ("OBJECT_MISSING", "patients.csv.gz")


# ---- fix round 1: data faults are LoadErrors naming the file (I2), CSV edge cases (P1g) ---------------------------------

@pytest.mark.parametrize("data,code", [
    (b"not a gzip stream", "GZIP_CORRUPT"),
    (gzip.compress(csv_bytes(PROBLEMS, problem_rows(3, 100)), mtime=0)[:-6], "GZIP_CORRUPT"),          # truncated
    (gzip.compress(b"Client Record Number 1,src_problem_id\r\nPMX900101,\xff1\r\n", mtime=0), "CSV_ENCODING"),
    (b"", "CSV_HEADER_MISSING"),                                                                       # a 0-byte part
    (gzip.compress(b"", mtime=0), "CSV_HEADER_MISSING"),
], ids=["not_gzip", "truncated", "not_utf8", "zero_bytes", "empty_gzip"])
def test_a_damaged_ehr_part_is_refused_with_a_code_and_the_segment_name(env, ctx, ready, data, code):
    env.objects.put(ehr_key("B0002", "EHR_S01_problems"), data)
    with pytest.raises(loads.LoadError) as err:
        loads.build_full_load(ctx, ready)
    assert (err.value.code, err.value.file) == (code, "EHR_S01_problems")
    assert "TESTPATIENT" not in str(err.value) and env.state.loads == {}


def test_an_oversized_field_is_a_parse_fault(env, ctx, ready):
    previous = csv.field_size_limit(50)
    try:
        with pytest.raises(loads.LoadError) as err:
            loads.build_full_load(ctx, ready)
    finally:
        csv.field_size_limit(previous)
    assert err.value.code == "CSV_PARSE"


def test_an_object_listed_but_gone_is_object_missing(env, ctx, ready):
    real = env.objects.download

    def vanished(key, path):
        if key.endswith("EHR_S01_problems.csv.gz"):
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        real(key, path)

    env.objects.download = vanished
    with pytest.raises(loads.LoadError) as err:
        loads.build_full_load(ctx, ready)
    assert (err.value.code, err.value.file) == ("OBJECT_MISSING", "EHR_S01_problems")


def test_a_transient_s3_error_is_not_turned_into_a_load_error(env, ctx, ready):
    def throttled(key, path):
        raise ClientError({"Error": {"Code": "SlowDown"}}, "GetObject")

    env.objects.download = throttled
    with pytest.raises(ClientError):
        loads.build_full_load(ctx, ready)                  # the building stage retries it later


def test_quoted_commas_doubled_quotes_and_line_breaks_survive_in_pm_and_ehr_files(env, ctx, ready):
    tricky = [["Legacy Patient ID", "PMX900101", "TEST, PATIENT", "01/15/1970", 'say "hi"', "11/23/2026", "6001"],
              ["Legacy Patient ID", "PMX900102", "TESTPATIENT", "01/15/1970", "line one\r\nline two", "11/23/2026", "6002"]]
    env.objects.put(ehr_key("B0001", "EHR_S01_problems"), gz(PROBLEMS, tricky))
    demo = csv_bytes(["Last Name", "Record Number Category 1", "Client Record Number 1"],
                     [["TEST, PATIENT", "Legacy Patient ID", pid] for pid in RUN_PIDS[:2]]
                     + [['TEST "Q"', "Legacy Patient ID", RUN_PIDS[2]], ["TEST\r\nPATIENT", "Legacy Patient ID", RUN_PIDS[3]]])
    env.objects.put(EXPORT + "demographicsmatch.csv", demo)
    load = loads.build_full_load(ctx, ready)
    assert env.objects.data[LOAD + "demographicsmatch.csv"] == demo and load.files["demographicsmatch.csv"] == 4
    rows = read_csv(env.objects.data[LOAD + "clinical/EHR_S01_problems.csv"])
    assert rows[1:3] == tricky and load.files["clinical/EHR_S01_problems.csv"] == 2 + 3
    assert reconciliation(env)["balanced"] is True


def test_a_utf8_bom_in_a_part_or_the_export_is_not_part_of_the_header(env, ctx, ready):
    bom = b"\xef\xbb\xbf"
    env.objects.put(ehr_key("B0002", "EHR_S01_problems"), gzip.compress(bom + csv_bytes(PROBLEMS, problem_rows(1, 200)), mtime=0))
    demo_key = EXPORT + "demographicsmatch.csv"
    env.objects.put(demo_key, b"\xef\xbb\xbf" + env.objects.data[demo_key])
    load = loads.build_full_load(ctx, ready)
    assert read_csv(env.objects.data[LOAD + "clinical/EHR_S01_problems.csv"])[0] == PROBLEMS
    assert load.keys["demographicsmatch.csv"] == ("Client Record Number 1",) and reconciliation(env)["balanced"] is True


def test_a_header_only_segment_is_delivered_with_zero_rows(env, ctx, ready):
    for batch_id in ("B0001", "B0002"):
        env.objects.put(ehr_key(batch_id, "EHR_S08_surgical_history"), gz(["Client Record Number 1", "src_problem_id"], []))
    load = loads.build_full_load(ctx, ready)
    assert load.files["clinical/EHR_S08_surgical_history.csv"] == 0
    assert reconciliation(env)["clinical"]["EHR_S08_surgical_history"] == {"rows_in": 0, "rows_out": 0, "batches": 2,
                                                                                 "excluded_rows": 0}
    assert manifest(env, "EHR_S08_surgical_history") == []


# ---- M5 re-review follow-ups ------------------------------------------------------------------------------------------------

def test_demographicsmatch_without_its_record_category_is_refused(env, ctx):
    put_batches(env)
    put_export(env)
    env.objects.put(EXPORT + "demographicsmatch.csv",
                    csv_bytes(["Last Name", "Client Record Number 1"], [["TESTPATIENT", pid] for pid in RUN_PIDS]))
    with pytest.raises(loads.LoadError) as err:
        loads.build_full_load(ctx, building())
    assert (err.value.code, err.value.file) == ("KEY_COLUMN_MISSING", "demographicsmatch")


def test_a_full_load_exporting_no_patient_is_not_balanced(env, ctx):
    put_batches(env)
    put_export(env, pids=[])
    loads.build_full_load(ctx, building())
    assert reconciliation(env)["population"]["exported"] == 0 and reconciliation(env)["balanced"] is False


# ---- M6 fix round 1: clinical rows of patients the ETL excluded are not delivered (I4) ----------------------------------

def test_clinical_rows_and_documents_of_excluded_patients_are_not_delivered(env, ctx, ready):
    demo = read_csv(env.objects.data[EXPORT + "demographicsmatch.csv"])
    env.objects.put(EXPORT + "demographicsmatch.csv", csv_bytes(demo[0], [r for r in demo[1:] if r[3] != "PMX900102"]))
    loads.build_full_load(ctx, ready)                         # PMX900102 excluded by the ETL (e.g. obsolete / merged)
    problems = read_csv(env.objects.data[LOAD + "clinical/EHR_S01_problems.csv"])[1:]
    assert all(r[1] != "PMX900102" for r in problems) and len(problems) == 4
    recon = reconciliation(env)
    assert recon["clinical"]["EHR_S01_problems"] == {"rows_in": 5, "rows_out": 4, "batches": 2, "excluded_rows": 1}
    assert recon["excluded"] == {"excluded_patients": 1, "excluded_clinical_rows": 1, "excluded_document_rows": 0}
    assert recon["balanced"] is True



def test_padded_patient_ids_are_matched_in_the_full_load(env, ctx, ready):
    demo = read_csv(env.objects.data[EXPORT + "demographicsmatch.csv"])
    env.objects.put(EXPORT + "demographicsmatch.csv", csv_bytes(demo[0], [r[:3] + [f" {r[3]} "] for r in demo[1:]]))
    loads.build_full_load(ctx, ready)
    assert reconciliation(env)["excluded"]["excluded_clinical_rows"] == 0
    assert reconciliation(env)["population"]["exported"] == 4
