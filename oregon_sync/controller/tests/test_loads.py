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

from oregon_sync.common import keys
from oregon_sync.controller import loads, row_hash
from oregon_sync.controller.items import Batch, Load, Run
from oregon_sync.controller.stages import StageContext
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, FakeBox

RUN_ID = "R20261123120000"
LOAD = f"{CLIENT}/athena-loads/L001/"
EXPORT = f"{CLIENT}/extracts/run_7/"
COUNTS = {"PatientProfile": {"landed": 2, "loaded": 2, "nulled": 0}, "ehr_s01_problems": {"landed": 1, "loaded": 1, "nulled": 1}}
PROBLEMS = ["Record Number Category 1", "Client Record Number 1", "Last Name", "DOB", "Problem Code", "src_problem_id"]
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


def put_export(env, skip=()) -> None:
    files = {
        "demographicsmatch": (["Last Name", "DOB", "Record Number Category 1", "Client Record Number 1"],
                              [["TESTPATIENT", "01/15/1970", "Legacy Patient ID", f"PMX90010{i}"] for i in range(1, 5)]),
        "patientinsurance": (["Last Name", "Client Record Number 1", "Insurance Type"],
                             [["TESTPATIENT", "PMX900101", "Primary"], ["TESTPATIENT", "PMX900101", "Secondary"]]),
        "appointment_future": (APPT, [["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "12/01/2026", "09:00", "PMX900101", ""]]),
        "appointment_history": (APPT, [["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "01/15/2026", "09:00", "PMX900101", ""],
                                       ["TESTPATIENT", "01/15/1970", "NEURO", "DOC A", "01/15/2026", "09:00", "PMX900101", ""]]),
        "encounter_history": (["Client Record Number", "Encounter ID"], [["PMX900101", "7001"], ["PMX900102", "7002"]]),
        "provider_worksheet": (["PM Provider ID", "PM Name (crosswalk key)"], [["11", "DOC A"]]),
        "clientrecordnumber": (["Record Number Category", "Client Record Number"],
                               [["Legacy Patient ID", "PMX900101"], ["Legacy EHR ID", "TEST-0001"]]),
    }
    for name, (header, rows) in files.items():
        if name not in skip:
            env.objects.put(f"{EXPORT}{name}.csv", csv_bytes(header, rows))
    env.objects.put(f"{EXPORT}raw/patient.csv", csv_bytes(["x"], [["raw input, not delivered"]]))


def ehr_key(batch_id: str, name: str) -> str:
    return keys.part_key(CLIENT, RUN_ID, batch_id, "ehr", f"{name}.csv.gz")


def attach_key(batch_id: str) -> str:
    return keys.part_key(CLIENT, RUN_ID, batch_id, "attachments", "attachments.csv.gz")


def problem_rows(n: int, start: int) -> list[list[str]]:
    return [["Legacy Patient ID", f"PMX9{start + i:05d}", "TESTPATIENT", "01/15/1970", "1234", str(5000 + start + i)]
            for i in range(n)]


def put_batches(env, batches: int = 2) -> None:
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
    return gzip.decompress(env.objects.data[f"{LOAD}_hashes/{name}.csv.gz"]).decode("ascii").splitlines()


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
    assert {line.split(",")[1] for line in manifest(env, "EHR_S01_problems")} == {row_hash.row_hash(r) for r in problems}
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
    assert recon["clinical"]["EHR_S01_problems"] == {"rows_in": 5, "rows_out": 5, "batches": 2}
    assert recon["clinical"]["EHR_S05_vitals_B"] == {"rows_in": 2, "rows_out": 2, "batches": 1}
    assert recon["documents"] == {"rows_in": 5, "uploaded": 2, "rows_out": 2,
                                  "not_uploaded": {"failed/FILE_LOCKED": 1, "rejected/FILE_MISSING": 2}}
    assert recon["staging"] == {"PatientProfile": {"landed": 4, "loaded": 4, "nulled": 0},
                                "ehr_s01_problems": {"landed": 2, "loaded": 2, "nulled": 2}}
    demo = recon["files"]["demographicsmatch.csv"]
    assert demo == {"rows": 4, "manifest_rows": 4, "distinct_keys": 4, "duplicate_keys": 0, "key": ["Client Record Number 1"]}
    assert recon["files"]["provider_worksheet.csv"] == {"rows": 1, "hashed": False}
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
    assert reconciliation(env)["documents"] == {"rows_in": 0, "uploaded": 0, "rows_out": 0, "not_uploaded": {}}


def test_load_item_awaits_approval_with_rows_per_file(env, ctx, ready):
    load = loads.build_full_load(ctx, ready)
    assert env.state.loads["L001"] == load
    assert (load.status, load.version, load.approved_by) == ("awaiting_approval", 0, None)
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
