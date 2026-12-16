"""encounter_plan: every document of the live list is either a visit note to pull or counted with the reason it is not."""
import csv
import gzip

import pytest

from oregon_sync.tools import encounter_plan as plan
from oregon_sync.tools.clinical_extract_tool import ToolError
from oregon_sync.tools.documents_tool import documents_from_file

COLUMNS = ("Client Record Number 1", "src_document_id", "src_doc_type", "src_status", "practice_owned", "Document Date/Time")


def doc(doc_id="900", pm="77", kind="Office Visit", status="S", owned="BOTH", when="03/14/2025 09:30"):
    return dict(zip(COLUMNS, (pm, doc_id, kind, status, owned, when), strict=True))


@pytest.fixture
def run(tmp_path):
    def _run(*batches):
        for n, rows in enumerate(batches, 1):
            path = tmp_path / "index" / f"b{n:04d}" / "EHR_S09_documents_index.csv.gz"
            path.parent.mkdir(parents=True)
            with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, COLUMNS)
                writer.writeheader()
                writer.writerows(rows)
        counts = plan.build(tmp_path / "index", tmp_path / "out")
        with (tmp_path / "out" / plan.REPORT_FILE).open(encoding="utf-8", newline="") as fh:
            report = {(r["document_type"], r["year"], r["decision"]): int(r["documents"]) for r in csv.DictReader(fh)}
        return counts, documents_from_file(tmp_path / "out" / plan.NOTES_FILE), report
    return _run


@pytest.mark.parametrize("kind", ["Office Visit", "Telehealth", "Office Procedure", "Consult", "Clinic Consult",
                                  "Virtual Check In"])
def test_every_visit_type_is_pulled(run, kind):
    _c, notes, _r = run([doc(kind=kind)])
    assert notes == {"77": ["900"]}


@pytest.mark.parametrize(("row", "reason"), [
    (doc(kind="Phone Note"), "NOT_A_VISIT"), (doc(kind="Research Visit"), "ASK_ONA"),
    (doc(kind="Progress Note - Exp"), "SUMMARY_EXPORT"), (doc(status="U"), "NOT_SIGNED"),
    (doc(owned="N"), "NOT_ONA"), (doc(pm=" "), "NO_PM_ID")])
def test_a_document_left_out_is_counted_with_its_reason(run, row, reason):
    counts, notes, report = run([row, doc("901")])
    assert notes == {"77": ["901"]} and counts[reason] == 1
    assert report[(row["src_doc_type"], "2025", reason)] == 1


def test_all_years_are_pulled_and_a_note_without_a_date_is_not_lost(run):
    _c, notes, report = run([doc("1", when="01/02/1998 08:00"), doc("2", when="")])
    assert notes == {"77": ["1", "2"]} and report[("Office Visit", "no date", "PULL")] == 1


def test_document_listed_in_two_batches_is_pulled_once(run):
    counts, notes, _r = run([doc()], [doc()])
    assert notes == {"77": ["900"]} and counts["PULL"] == 1


def test_document_under_two_patients_stops_the_plan(run):
    with pytest.raises(ToolError, match="two patients"):
        run([doc(pm="77")], [doc(pm="78")])


def test_list_made_without_the_ona_user_list_stops_the_plan(run):
    with pytest.raises(ToolError, match="user list"):
        run([doc(owned="UNCONFIRMED")])


def test_empty_folder_stops_the_plan(tmp_path):
    with pytest.raises(ToolError, match="no document list"):
        plan.build(tmp_path, tmp_path / "out")
