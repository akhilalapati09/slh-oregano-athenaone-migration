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
    """The manifest's row lines (after its #key= header line)."""
    with gzip.open(path, "rt", encoding="ascii", newline="") as fh:
        return fh.read().splitlines()[1:]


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
    assert stats.note == rh.APPOINTMENT_NOTE and "NOT safe" in stats.note and "duplicate_keys > 0" in stats.note
    assert stats.distinct_keys == 2


def test_an_appointment_file_with_duplicate_preferred_keys_also_carries_the_note(tmp_path):
    spec = rh.ATHENA_FILES["appointment_future"]
    header = ["Client Record Number", "Appointment Date", "Start Time", "Provider Name", "Department",
              "Appointment Record Number 1"]
    rows_ = [["PMX900001", "01/15/2026", "09:00", "DOC A", "NEURO", "5001"]] * 2
    stats = rh.hash_csv(write_csv(tmp_path / "a.csv", header, rows_), "appointment_future", spec, tmp_path / "a.gz", tmp_path)
    assert stats.key == ("Appointment Record Number 1",) and stats.duplicate_keys == 1 and stats.note == rh.APPOINTMENT_NOTE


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


def test_the_manifest_starts_with_its_key_columns_and_open_manifest_reads_them(tmp_path):
    data = write_csv(tmp_path / "f.csv", HEADER, rows(3))
    rh.hash_csv(data, "f", SPEC, tmp_path / "m.csv.gz", tmp_path)
    first = gzip.decompress((tmp_path / "m.csv.gz").read_bytes()).decode("ascii").splitlines()[0]
    assert first == '#key=["Client Record Number 1"]'
    with rh.open_manifest(tmp_path / "m.csv.gz") as (key, lines):
        assert key == rh.ManifestKey(("Client Record Number 1",), ())
        pairs = list(lines)
    assert [f"{k},{r}" for k, r in pairs] == manifest_lines(tmp_path / "m.csv.gz") and len(pairs) == 3


def test_open_manifest_refuses_a_file_without_the_key_line(tmp_path):
    path = tmp_path / "old.csv.gz"
    path.write_bytes(gzip.compress(b"ab,cd\n", mtime=0))
    with pytest.raises(rh.LoadError) as err, rh.open_manifest(path):
        pass
    assert err.value.code == "MANIFEST_KEY_MISSING"


def test_a_duplicate_header_name_is_refused(tmp_path):
    path = write_csv(tmp_path / "f.csv", ["Client Record Number 1", "DOB", "DOB"], [["PMX1", "01/15/1970", "x"]])
    for call in (lambda: rh.hash_csv(path, "demographicsmatch", SPEC, tmp_path / "m.gz", tmp_path),
                 lambda: rh.count_rows(path, "demographicsmatch")):
        with pytest.raises(rh.LoadError) as err:
            call()
        assert (err.value.code, err.value.file) == ("DUPLICATE_HEADER", "demographicsmatch")


def test_a_non_utf8_byte_is_a_csv_encoding_fault(tmp_path):
    path = tmp_path / "f.csv"
    path.write_bytes(b"Client Record Number 1,Last Name\r\nPMX1,TESTPATIENT\xff\r\n")
    with pytest.raises(rh.LoadError) as err:
        rh.hash_csv(path, "demographicsmatch", SPEC, tmp_path / "m.gz", tmp_path)
    assert (err.value.code, err.value.file) == ("CSV_ENCODING", "demographicsmatch")


def test_fields_beyond_the_default_csv_limit_are_read_and_the_explicit_limit_is_a_parse_fault(tmp_path):
    assert csv.field_size_limit() == rh.CSV_FIELD_LIMIT >= 16 * 1024 * 1024
    big = "x" * 200_000                                          # above the csv module's default of 131072
    path = write_csv(tmp_path / "f.csv", ["Client Record Number 1", "Notes"], [["PMX1", big]])
    assert rh.hash_csv(path, "f", SPEC, tmp_path / "m.gz", tmp_path).rows == 1
    previous = csv.field_size_limit(1000)
    try:
        with pytest.raises(rh.LoadError) as err:
            rh.hash_csv(path, "demographicsmatch", SPEC, tmp_path / "m.gz", tmp_path)
    finally:
        csv.field_size_limit(previous)
    assert (err.value.code, err.value.file) == ("CSV_PARSE", "demographicsmatch")


def test_quoted_commas_doubled_quotes_and_embedded_line_breaks_are_one_row_each(tmp_path):
    body = [["PMX1", "a,b"], ["PMX2", 'say "hi"'], ["PMX3", "line one\r\nline two"]]
    path = write_csv(tmp_path / "f.csv", ["Client Record Number 1", "Notes"], body)
    stats = rh.hash_csv(path, "f", SPEC, tmp_path / "m.gz", tmp_path)
    assert stats.rows == 3 and {line.split(",")[1] for line in manifest_lines(tmp_path / "m.gz")} == {
        rh.row_hash(r) for r in body}


def test_a_utf8_bom_is_not_part_of_the_first_header_name(tmp_path):
    path = tmp_path / "f.csv"
    path.write_bytes("\ufeffClient Record Number 1,Last Name\r\nPMX1,TESTPATIENT\r\n".encode("utf-8"))
    assert rh.hash_csv(path, "f", SPEC, tmp_path / "m.gz", tmp_path).key == ("Client Record Number 1",)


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


def test_an_empty_appointment_file_keeps_the_preferred_key(tmp_path):
    header = ["Client Record Number", "Appointment Date", "Start Time", "Provider Name", "Department",
              "Appointment Record Number 1"]
    stats = rh.hash_csv(write_csv(tmp_path / "e.csv", header, []), "appointment_future", rh.ATHENA_FILES["appointment_future"],
                        tmp_path / "e.gz", tmp_path)
    assert stats.key == rh.APPOINTMENT_KEY and stats.note is None and stats.rows == 0



# ---- follow-up F1: volatile columns ------------------------------------------------------------------------------------------

VOLATILE = rh.FileSpec("synthetic", ("src_problem_id",), volatile=("Extraction Date",))
CLINICAL = ["Client Record Number 1", "Problem Code", "Extraction Date", "src_problem_id"]


def test_a_volatile_column_is_left_out_of_the_row_hash_only(tmp_path):
    first = write_csv(tmp_path / "a.csv", CLINICAL, [["PMX1", "A", "11/23/2026", "7001"]])
    second = write_csv(tmp_path / "b.csv", CLINICAL, [["PMX1", "A", "11/24/2026", "7001"]])
    rh.hash_csv(first, "EHR_S01_problems", VOLATILE, tmp_path / "a.gz", tmp_path)
    rh.hash_csv(second, "EHR_S01_problems", VOLATILE, tmp_path / "b.gz", tmp_path)
    assert manifest_lines(tmp_path / "a.gz") == manifest_lines(tmp_path / "b.gz")
    with rh.open_manifest(tmp_path / "a.gz") as (key, lines):
        assert key == rh.ManifestKey(("src_problem_id",), ("Extraction Date",)) and len(list(lines)) == 1


def test_a_missing_volatile_column_is_refused_with_the_file_name(tmp_path):
    path = write_csv(tmp_path / "a.csv", ["Client Record Number 1", "src_problem_id"], [["PMX1", "7001"]])
    with pytest.raises(rh.LoadError) as err:
        rh.hash_csv(path, "EHR_S01_problems", VOLATILE, tmp_path / "a.gz", tmp_path)
    assert (err.value.code, err.value.file) == ("VOLATILE_COLUMN_MISSING", "EHR_S01_problems")


def test_the_registry_marks_the_extraction_date_of_s01_to_s04_volatile():
    volatile = {name: spec.volatile for name, spec in rh.ATHENA_FILES.items() if spec.volatile}
    assert volatile == {name: ("Extraction Date",) for name in
                        ("EHR_S01_problems", "EHR_S02_medications", "EHR_S03_allergies", "EHR_S04_immunizations")}


def test_every_extraction_time_column_of_the_ehr_queries_is_volatile():
    """Every output column computed from SYSDATE alone (a run stamp) is volatile; SYSDATE inside a CASE decides a status
    (a real change over time) and is not."""
    for job in ehr_jobs():
        stamps = re.findall(r'TO_CHAR\(SYSDATE[^)]*\)\s+AS\s+"([^"]+)"', job["sql"])
        assert set(stamps) == set(rh.ATHENA_FILES[job["key"]].volatile), job["key"]
