"""Unit tests for oregon_sync/controller/row_hash.py: canonical row encoding, the key registry (checked against the ETL
output views and the signed-off EHR queries) and the sorted hash manifest. Synthetic data only; no network.
   py -m pytest oregon_sync/controller/tests/test_row_hash.py -q"""
from __future__ import annotations

import csv
import gzip
import re
import sys
from pathlib import Path

import pytest

from oregon_sync.controller import row_hash as rh

REPO = Path(__file__).resolve().parents[3]


def write_csv(path: Path, header, rows) -> Path:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\r\n")
        writer.writerow(header)
        writer.writerows(rows)
    return path


def manifest_lines(path: Path) -> list[str]:
    with gzip.open(path, "rt", encoding="ascii", newline="") as fh:
        return fh.read().splitlines()


# ---- encoding -----------------------------------------------------------------------------------------------------------------

def test_row_hash_encoding_is_unambiguous():
    assert rh.row_hash(["a,b", "c"]) != rh.row_hash(["a", "b,c"])
    assert rh.row_hash(["a", ""]) != rh.row_hash(["a"])
    assert rh.row_hash(['x"', "y"]) != rh.row_hash(["x", '"y'])
    assert re.fullmatch(r"[0-9a-f]{64}", rh.row_hash(["TESTPATIENT", "01/15/1970"]))


def test_key_hash_includes_the_key_columns():
    assert rh.key_hash(("Client Record Number 1",), ("PMX1",)) == rh.key_hash(("Client Record Number 1",), ("PMX1",))
    assert rh.key_hash(("Client Record Number 1",), ("PMX1",)) != rh.key_hash(("Client Record Number",), ("PMX1",))
    assert rh.key_hash(("A", "B"), ("1", "23")) != rh.key_hash(("A", "B"), ("12", "3"))


# ---- manifests ----------------------------------------------------------------------------------------------------------------

SPEC = rh.FileSpec("synthetic", ("Client Record Number 1",))
HEADER = ["Last Name", "DOB", "Client Record Number 1"]


def rows(n: int, start: int = 0) -> list[list[str]]:
    return [["TESTPATIENT", "01/15/1970", f"PMX{900000 + i}"] for i in range(start, start + n)]


def test_manifest_has_one_sorted_line_per_row(tmp_path):
    data = write_csv(tmp_path / "f.csv", HEADER, rows(7))
    stats = rh.hash_csv(data, "f", SPEC, tmp_path / "m.csv.gz", tmp_path)
    lines = manifest_lines(tmp_path / "m.csv.gz")
    assert (stats.rows, stats.manifest_rows, stats.distinct_keys, stats.duplicate_keys) == (7, 7, 7, 0)
    assert stats.key == SPEC.key and stats.note is None
    assert lines == sorted(lines) and all(re.fullmatch(r"[0-9a-f]{64},[0-9a-f]{64}", line) for line in lines)
    expected = {f"{rh.key_hash(SPEC.key, (r[2],))},{rh.row_hash(r)}" for r in rows(7)}
    assert set(lines) == expected


def test_manifest_is_stable_and_the_external_merge_matches_the_in_memory_sort(tmp_path):
    data = write_csv(tmp_path / "f.csv", HEADER, rows(25) + rows(3))          # 3 duplicate keys
    rh.hash_csv(data, "f", SPEC, tmp_path / "small.csv.gz", tmp_path, chunk=4)   # 7 sorted runs merged
    rh.hash_csv(data, "f", SPEC, tmp_path / "big.csv.gz", tmp_path)
    again = rh.hash_csv(data, "f", SPEC, tmp_path / "again.csv.gz", tmp_path, chunk=4)
    small = (tmp_path / "small.csv.gz").read_bytes()
    assert small == (tmp_path / "big.csv.gz").read_bytes() == (tmp_path / "again.csv.gz").read_bytes()
    assert (again.rows, again.manifest_rows, again.distinct_keys, again.duplicate_keys) == (28, 28, 25, 3)
    assert [p.name for p in tmp_path.iterdir() if p.is_dir()] == []          # sort runs removed


def test_preferred_key_used_when_every_row_has_it_else_the_fallback_with_its_note(tmp_path):
    spec = rh.ATHENA_FILES["appointment_history"]
    header = ["Last Name", "Department", "Provider Name", "Appointment Date", "Start Time", "Client Record Number",
              "Appointment Record Number 1"]
    filled = [["TESTPATIENT", "NEURO", "DOC A", "01/15/2026", "09:00", "PMX900001", "5001"],
              ["TESTPATIENT", "NEURO", "DOC A", "01/15/2026", "09:30", "PMX900001", "5002"]]
    stats = rh.hash_csv(write_csv(tmp_path / "a.csv", header, filled), "appointment_history", spec, tmp_path / "a.gz", tmp_path)
    assert stats.key == ("Appointment Record Number 1",) and stats.note is None
    blank = [r[:-1] + [""] for r in filled[:1]] + filled[1:]                 # one row without the PM appointment id
    stats = rh.hash_csv(write_csv(tmp_path / "b.csv", header, blank), "appointment_history", spec, tmp_path / "b.gz", tmp_path)
    assert stats.key == ("Client Record Number", "Appointment Date", "Start Time", "Provider Name", "Department")
    assert stats.note == ("appointment key: composite - a rescheduled appointment will appear as a cancellation plus a new "
                          "appointment in delta loads until Appointment Record Number 1 carries the PM appointment id")
    assert stats.distinct_keys == 2


@pytest.mark.parametrize("header,body,code", [
    (["Last Name", "DOB"], [["TESTPATIENT", "01/15/1970"]], "KEY_COLUMN_MISSING"),
    (HEADER, [["TESTPATIENT", "01/15/1970"]], "CSV_ROW_WIDTH"),
    ([], [], "CSV_HEADER_MISSING"),
])
def test_unusable_files_are_refused_with_the_file_name(tmp_path, header, body, code):
    path = tmp_path / "f.csv"
    if header:
        write_csv(path, header, body)
    else:
        path.write_bytes(b"")
    with pytest.raises(rh.LoadError) as err:
        rh.hash_csv(path, "demographicsmatch", SPEC, tmp_path / "m.gz", tmp_path)
    assert (err.value.code, err.value.file) == (code, "demographicsmatch")
    assert "TESTPATIENT" not in str(err.value)


def test_count_rows_of_an_unhashed_file(tmp_path):
    assert rh.count_rows(write_csv(tmp_path / "w.csv", HEADER, rows(4)), "w") == 4


# ---- the registry against its sources -----------------------------------------------------------------------------------------

OUT_VIEWS = (REPO / "etl" / "sql" / "50_out_views.sql").read_text(encoding="utf-8")
EHR_QUERIES = REPO / "sql" / "oregon_migration_queries" / "3_ehr_extract"


def view_columns(view: str) -> list[str]:
    body = re.search(rf"CREATE OR ALTER VIEW out\.{view} AS(.*?)\nGO", OUT_VIEWS, re.S).group(1)
    return re.findall(r"AS \[([^\]]+)\]", body)


@pytest.mark.parametrize("name", ["demographicsmatch", "patientinsurance", "appointment_future", "appointment_history",
                                  "encounter_history", "clientrecordnumber"])
def test_etl_file_keys_are_columns_of_their_output_view(name):
    spec = rh.ATHENA_FILES[name]
    columns = view_columns(name)
    assert spec.hashed and spec.key and set(spec.key + spec.fallback) <= set(columns), name


def test_provider_worksheet_is_not_hashed():
    assert not rh.ATHENA_FILES["provider_worksheet"].hashed


def ehr_jobs() -> list[dict]:
    sys.path.insert(0, str(REPO / "ehr_bridge"))
    try:
        import clinical_extract
    finally:
        sys.path.pop(0)
    return clinical_extract.query_jobs(sorted(EHR_QUERIES.glob("EHR_S0*.sql")))


def test_every_ehr_output_is_in_the_registry_with_key_columns_from_its_query():
    jobs = ehr_jobs()
    assert {j["key"] for j in jobs} == {n for n in rh.ATHENA_FILES if n.startswith("EHR_")}
    for job in jobs:
        spec = rh.ATHENA_FILES[job["key"]]
        if not job["per_patient"] or job["key"] == "EHR_S00_patient_scope":
            assert not spec.hashed, job["key"]                      # lookup outputs and the patient scope: no hashes
            continue
        assert spec.hashed and spec.key, job["key"]
        for column in spec.key:                                     # src_ aliases are written lower case by the extractor
            assert re.search(rf"(?i)\b(AS\s+{column}|\.{column})\b", job["sql"]), (job["key"], column)


def test_documents_key_is_the_manifest_document_id():
    assert rh.ATHENA_FILES["documents"].key == ("DOCUMENT_ID",)
