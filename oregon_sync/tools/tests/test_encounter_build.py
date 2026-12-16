"""Stage 3 encounter build: fetched note parts -> one JSON per patient + a report that accounts for every note. Synthetic."""
import csv
import gzip
import hashlib
import io
import json

import pytest

from oregon_sync.tools import encounter_build as eb

NOTE = "Chief Complaint: Headache\nImpression:\nMigraine\n"
COLUMNS = ("Client Record Number 1", "Last Name", "First Name", "DOB", "Legal Sex", "Document Date/Time", "src_ehr_mrn",
           "src_document_id", "src_doc_type", "src_location_id", "src_signed_by", "src_owner_pvid", "src_signer_pvid",
           "src_part_document_id", "src_note_format", "s3_key", "sha256", "status", "reason", "print_provider")


def part(doc="900", part_id=None, text=NOTE, pm="77", when="03/14/2025 09:30", **over):
    part_id = part_id or doc
    row = {"Client Record Number 1": pm, "Last Name": "TEST", "First Name": "SYNTHETIC", "DOB": "01/01/1980",
           "Legal Sex": "Male", "Document Date/Time": when, "src_ehr_mrn": f"M{pm}", "src_document_id": doc,
           "src_doc_type": "Office Visit", "src_location_id": "5", "src_signed_by": "Signer, Sam", "src_owner_pvid": "11",
           "src_signer_pvid": "12", "src_part_document_id": part_id, "src_note_format": "txt", "s3_key": f"k/{part_id}.txt",
           "sha256": hashlib.sha256(text.encode()).hexdigest(), "status": "uploaded", "reason": "", "print_provider": ""}
    return {**row, **over}, text


class FakeS3:
    def __init__(self, texts):
        self.texts, self.reads = texts, 0

    def get_object(self, Bucket, Key):
        self.reads += 1
        return {"Body": io.BytesIO(self.texts[Key].encode())}


def write_gz(path, columns, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, columns)
        w.writeheader()
        w.writerows(rows)


@pytest.fixture
def run(tmp_path):
    def _run(*parts, problems=()):
        write_gz(tmp_path / "notes" / "b0001" / "documents.csv.gz", COLUMNS, [r for r, _t in parts])
        if problems:
            write_gz(tmp_path / "ehr" / "b0001" / "EHR_S01_problems.csv.gz", tuple(problems[0]), problems)
        s3 = FakeS3({r["s3_key"]: t for r, t in parts})
        eb.fetch_parts(s3, "bucket", tmp_path / "notes")
        counts = eb.build(tmp_path / "notes", tmp_path / "ehr", tmp_path / "out")
        with (tmp_path / "out" / eb.REPORT_FILE).open(encoding="utf-8", newline="") as fh:
            report = {r["document_id"]: r for r in csv.DictReader(fh)}
        files = {p.name: json.loads(p.read_text(encoding="utf-8"))["encounters"]
                 for p in (tmp_path / "out" / "json").glob("*.json")}
        return counts, report, files, s3
    return _run


def test_addendum_never_overwrites_the_visit_note(run):
    _c, _r, files, _s = run(part(), part(part_id="901", text="Late lab result reviewed."))
    (enc,) = files["77_encounters.json"]
    assert enc["encounterNotes"]["reason_for_visit"]["raw"] == "Headache"
    assert enc["source"]["addenda"] == [{"document_id": "901", "raw": "Late lab result reviewed."}]


def test_encounters_of_a_patient_are_in_date_order(run):
    _c, _r, files, _s = run(part("1", when="01/05/2026 08:00"), part("2", when="12/01/2019 08:00"), part("3", pm="88"))
    assert [e["encounterId"] for e in files["77_encounters.json"]] == ["2", "1"]
    assert len(files["88_encounters.json"]) == 1


def test_note_the_agent_found_empty_still_gives_an_encounter(run):
    row, _ = part(status="rejected", reason="NOTE_EMPTY", s3_key="", sha256="", src_note_format="")
    counts, report, files, _s = run((row, ""))
    assert report["900"]["status"] == "JSON" and report["900"]["note_kind"] == "EMPTY"
    assert len(files["77_encounters.json"]) == 1 and counts["failed"] == 0


def test_changed_file_fails_that_note_only(run):
    counts, report, files, _s = run(part("1", sha256="0" * 64), part("2"))
    assert (report["1"]["status"], report["1"]["reason"]) == ("FAILED", "SHA_MISMATCH")
    assert [e["encounterId"] for e in files["77_encounters.json"]] == ["2"]
    assert (counts["notes"], counts["json"], counts["failed"]) == (2, 1, 1)


def test_note_that_could_not_be_uploaded_is_reported(run):
    _c, report, _f, _s = run(part(status="failed", reason="UPLOAD_FAILED"))
    assert (report["900"]["status"], report["900"]["reason"]) == ("FAILED", "UPLOAD_FAILED")


def test_one_bad_note_does_not_stop_the_build(run, monkeypatch):
    real = eb.encounter
    monkeypatch.setattr(eb, "encounter", lambda row, *a: 1 / 0 if row["src_document_id"] == "1" else real(row, *a))
    counts, report, _f, _s = run(part("1"), part("2"))
    assert report["1"]["reason"] == "BUILD_ERROR:ZeroDivisionError"
    assert counts["json"] == 1


def test_report_lists_the_sections_left_empty(run):
    _c, report, _f, _s = run(part())
    assert "review_of_systems" in report["900"]["empty_sections"]
    assert "reason_for_visit" not in report["900"]["empty_sections"]


def test_provider_is_the_printed_owner_then_the_owner_name_then_the_signer(run):
    owner = json.dumps({"first": "Olive", "middle": "Q", "last": "Owner", "suffix": "MD"})
    _c, _r, files, _s = run(part("1", print_provider=owner), part("2", src_owner_pvid="12"), part("3", src_owner_pvid="99"))
    names = {e["encounterId"]: e["encounterNotes"]["encounter_details"]["provider"] for e in files["77_encounters.json"]}
    assert names == {"1": "Olive Q Owner MD", "2": "Sam Signer", "3": "Sam Signer"}


def test_second_fetch_reads_nothing_again(run, tmp_path):
    *_rest, s3 = run(part())
    before = s3.reads
    eb.fetch_parts(s3, "bucket", tmp_path / "notes")
    assert s3.reads == before


def test_problems_are_matched_to_the_note_they_were_entered_in(run):
    p = {"src_entered_in_document": "900", "Problem Note": "Migraine", "src_code": "x", "ICD-10 Codes": "G43.009",
         "Problem Code": "1", "include_flag": "Y"}
    _c, _r, files, _s = run(part(), problems=[p, {**p, "src_entered_in_document": "5", "Problem Note": "Other"}])
    assert files["77_encounters.json"][0]["encounterNotes"]["assessment"]["parsed"] == ["Migraine (G43.009)"]


def test_rebuild_replaces_the_earlier_json(run, tmp_path):
    run(part())
    stale = tmp_path / "out" / "json" / "55_encounters.json"
    stale.write_text("{}", encoding="utf-8")
    eb.build(tmp_path / "notes", tmp_path / "ehr", tmp_path / "out")
    assert not stale.exists()
