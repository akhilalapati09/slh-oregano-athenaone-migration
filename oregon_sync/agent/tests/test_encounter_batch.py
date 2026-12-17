"""encounter_run: the agent picks the visit notes itself and delivers note text, PDF and encounter JSON. Synthetic notes; the
databases and S3 are fakes, the PDF and the JSON are real."""
from __future__ import annotations

import csv
import gzip
import io
import json
from pathlib import Path

import pytest

from ehr_bridge import clinical_extract
from oregon_sync.agent import handlers as h
from oregon_sync.agent.encounter_batch import ENCOUNTERS, build_job
from oregon_sync.agent.note_page import Location, clinic_location
from oregon_sync.agent.sources.ehr import EhrSourceError
from oregon_sync.agent.tests.test_extract_ehr_images_and_notes import CLIENT, PRINT, RUN, S09, FakeEhr, _ctx
from oregon_sync.agent.tests.test_extract_note_pdf import POINTER, RTF, doc
from oregon_sync.agent.tests.test_handlers import FakeUploader
from oregon_sync.common import keys
from oregon_sync.common.protocol import Command, encode

S01 = ["Client Record Number 1", "src_entered_in_document", "Problem Note", "src_code", "ICD-10 Codes", "Problem Code",
       "include_flag"]
SECTIONS = "{\\rtf1\\ansi Chief Complaint: headache\\par\\par Assessment: stable and followed here for a long time\\par}"


def visit(number, patient="TP-1001", **over):
    return doc(number) | {"src_doc_type": "Office Visit", "Client Record Number 1": patient,
                          "Document Date/Time": "05/06/2021 08:00"} | over


class Ehr(FakeEhr):
    """S09 and S01 of the asked patients only, as the real queries do."""

    def __init__(self, rows, notes=None, problems=(), prints=None):
        ids = [r["src_document_id"] for r in rows]
        super().__init__(s09=rows, notes={i: [("0", i, RTF)] for i in ids} if notes is None else notes,
                         prints={i: PRINT for i in ids} if prints is None else prints)
        self.problems, self.place_reads = list(problems), 0

    def extract(self, pm_patient_ids, out_dir: Path, segments=()):
        out_dir.mkdir(parents=True)
        for name, cols, rows in (("EHR_S09_documents_index", S09, self.s09), ("EHR_S01_problems", S01, self.problems)):
            with gzip.open(out_dir / f"{name}.csv.gz", "wt", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, cols)
                w.writeheader()
                w.writerows({c: r.get(c, "") for c in cols} for r in rows if r["Client Record Number 1"] in pm_patient_ids)
        return {}

    def note_text(self, document_id):
        value = super().note_text(document_id)
        if isinstance(value, Exception):
            raise value
        return value

    def locations(self):
        self.place_reads += 1
        return {"5": Location("Clinic 1 Main St", "(555) 010-0199")}


def setup(tmp_path, ehr):
    up = FakeUploader()
    ctx = _ctx(tmp_path, ehr, up)
    ctx.job = build_job(ctx, tmp_path / "state")
    return ctx, up


def send(ctx, **params):
    result = h.REGISTRY["encounter_run"](Command("c1", RUN, "encounter_run", params, "2026-12-16T00:00:00Z"), ctx)
    assert "TESTPATIENT" not in encode(result) and "TP-1001" not in encode(result)
    return result


def work(ctx):
    for _ in range(20):
        if not ctx.job.step():
            return


def table(up, name, batch="b00001", source=ENCOUNTERS):
    data = up.files[keys.part_key(CLIENT, RUN, batch, source, name)]
    return list(csv.DictReader(io.StringIO(gzip.decompress(data).decode())))


def encounters(up, patient="TP-1001", batch="b00001"):
    return json.loads(up.files[keys.part_key(CLIENT, RUN, batch, ENCOUNTERS, f"{patient}_encounters.json")])["encounters"]


def test_start_for_all_patients_delivers_text_pdf_and_json(tmp_path):
    ctx, up = setup(tmp_path, Ehr([visit("301"), visit("302", "TP-1003")]))
    result = send(ctx, action="start", scope="all")
    assert result.status == "ok" and result.data["state"] == "running" and result.counts["patients"] == 2
    work(ctx)
    for patient, number in (("TP-1001", "301"), ("TP-1003", "302")):
        assert up.files[keys.patient_document_key(CLIENT, patient, number, "encounter.pdf")].startswith(b"%PDF")
        assert [e["encounterId"] for e in encounters(up, patient)] == [number]
    s = ctx.job.status()
    assert s["state"] == "done" and (s["counts"]["notes"], s["counts"]["json"], s["counts"]["pdf"]) == (2, 2, 2)


def test_the_agent_picks_the_visit_notes_and_counts_what_it_leaves_out(tmp_path):
    rows = [visit("301"), visit("302", src_status="U"), visit("303", practice_owned="OTHER"), visit("304", src_doc_type="Lab")]
    ctx, up = setup(tmp_path, Ehr(rows))
    send(ctx, action="start", scope="all")
    work(ctx)
    left = {(r["document_type"], r["decision"]): r["documents"] for r in table(up, "visit_notes_report.csv.gz")}
    assert left == {("Lab", "NOT_A_VISIT"): "1", ("Office Visit", "NOT_ONA"): "1", ("Office Visit", "NOT_SIGNED"): "1",
                    ("Office Visit", "PULL"): "1"}
    assert [r["document_id"] for r in table(up, "encounter_report.csv.gz")] == ["301"]


def test_chosen_documents_only(tmp_path):
    ctx, up = setup(tmp_path, Ehr([visit("301"), visit("302"), visit("303", src_doc_type="Research Visit")]))
    send(ctx, action="start", documents={"TP-1001": ["302", "303"]})
    work(ctx)
    assert sorted(e["encounterId"] for e in encounters(up)) == ["302", "303"]


def test_chosen_document_that_is_not_the_patients_is_reported_not_read(tmp_path):
    ehr = Ehr([visit("301")])
    ctx, up = setup(tmp_path, ehr)
    send(ctx, action="start", documents={"TP-1001": ["301", "999"]})
    work(ctx)
    assert ctx.job.status()["counts"]["excluded"] == 1 and "note:999" not in ehr.calls


def test_json_takes_the_diagnoses_from_the_problem_list(tmp_path):
    problem = {"Client Record Number 1": "TP-1001", "src_entered_in_document": "301", "Problem Note": "MIGRAINE",
               "ICD-10 Codes": "G43.909", "include_flag": "Y"}
    ctx, up = setup(tmp_path, Ehr([visit("301")], notes={"301": [("0", "301", SECTIONS)]}, problems=[problem]))
    send(ctx, action="start", scope="all")
    work(ctx)
    assert encounters(up)[0]["encounterNotes"]["assessment"]["parsed"] == ["MIGRAINE (G43.909)"]


def test_encounters_are_in_date_order_and_empty_or_pointer_notes_are_kept(tmp_path):
    rows = [visit("301"), visit("302", **{"Document Date/Time": "01/02/2019 10:00"}),
            visit("303", **{"Document Date/Time": "01/02/2018 10:00"})]
    ctx, up = setup(tmp_path, Ehr(rows, notes={"301": [("0", "301", RTF)], "302": [], "303": [("0", "303", POINTER)]}))
    send(ctx, action="start", scope="all")
    work(ctx)
    assert [(e["encounterId"], e["source"]["note_kind"]) for e in encounters(up)] == [
        ("303", "ATTACHMENT"), ("302", "EMPTY"), ("301", "SECTIONS")]
    assert {r["document_id"]: r["pdf_status"] for r in table(up, "encounter_report.csv.gz")} == {
        "301": "uploaded", "302": "", "303": "attached_file"}


def test_one_unreadable_note_is_reported_and_the_others_go_on(tmp_path):
    notes = {"301": EhrSourceError("EHR_NOTE_READ_FAILED", "S10"), "302": [("0", "302", RTF)]}
    ctx, up = setup(tmp_path, Ehr([visit("301"), visit("302")], notes=notes))
    send(ctx, action="start", scope="all")
    work(ctx)
    assert {r["document_id"]: (r["status"], r["reason"]) for r in table(up, "encounter_report.csv.gz")} == {
        "301": ("FAILED", "EHR_NOTE_READ_FAILED"), "302": ("JSON", "")}
    s = ctx.job.status()
    assert s["state"] == "done" and s["counts"]["json_failed"] == 1


@pytest.mark.parametrize("where", ["notes", "prints"])
def test_lost_database_connection_repeats_the_batch_instead_of_leaving_gaps(tmp_path, where):
    lost = EhrSourceError("EHR_NOTE_READ_FAILED", "S10")
    lost.__cause__ = clinical_extract.Transient("x")
    ehr = Ehr([visit("301")])
    good = getattr(ehr, where)["301"]
    getattr(ehr, where)["301"] = lost
    ctx, up = setup(tmp_path, ehr)
    send(ctx, action="start", scope="all")
    assert ctx.job.step() and ctx.job.status()["batches_done"] == 0 and ctx.job.status()["state"] == "running"
    assert not [k for k in up.files if k.endswith("_encounters.json")]
    getattr(ehr, where)["301"] = good
    ctx.job._not_before = 0.0
    work(ctx)
    assert ctx.job.status()["counts"]["pdf"] == 1


def test_note_listed_under_two_patients_is_delivered_once_and_reported(tmp_path):
    ctx, up = setup(tmp_path, Ehr([visit("301"), visit("301", "TP-1003")]))
    send(ctx, action="start", scope="all", batch_size=1)
    work(ctx)
    (row,) = table(up, "encounter_report.csv.gz", "b00002")
    assert (row["status"], row["reason"]) == ("FAILED", "DOCUMENT_TWO_PATIENTS")
    assert keys.patient_document_key(CLIENT, "TP-1003", "301", "encounter.pdf") not in up.files


def test_clinic_addresses_are_read_once_from_the_ehr(tmp_path):
    ehr = Ehr([visit("301"), visit("302", "TP-1003")])
    ctx, _up = setup(tmp_path, ehr)
    send(ctx, action="start", scope="all", batch_size=1)
    work(ctx)
    assert ehr.place_reads == 1


def test_job_waits_outside_the_window(tmp_path):
    ctx, _up = setup(tmp_path, Ehr([visit("301")]))
    send(ctx, action="start", scope="all")
    ctx.window = (h.time(1), h.time(2))
    assert not ctx.job.step() and ctx.job.status()["state"] == "running"


def test_status_pause_resume_cancel(tmp_path):
    ctx, _up = setup(tmp_path, Ehr([visit("301")]))
    assert send(ctx, action="status").data == {"state": "none"}
    send(ctx, action="start", scope="all")
    assert [send(ctx, action=a).data["state"] for a in ("pause", "resume", "cancel")] == ["paused", "running", "cancelled"]


@pytest.mark.parametrize("params", [
    {}, {"action": "go"}, {"action": "start"}, {"action": "start", "scope": "some"}, {"action": "status", "scope": "all"},
    {"action": "start", "scope": "all", "documents": {"TP-1001": ["1"]}}, {"action": "start", "documents": {"TP-1001": ["x"]}},
    {"action": "start", "documents": {"a b;c": ["1"]}}, {"action": "start", "documents": {"TP-1001": []}},
    {"action": "start", "scope": "all", "batch_size": 0}, {"action": "start", "scope": "all", "batch_size": True}])
def test_wrong_parameters_start_nothing(tmp_path, params):
    ctx, _up = setup(tmp_path, Ehr([visit("301")]))
    assert send(ctx, **params).error_code == "BAD_PARAMS" and ctx.job.status() == {"state": "none"}


def test_second_start_and_missing_user_list_are_refused(tmp_path):
    ctx, _up = setup(tmp_path, Ehr([visit("301")]))
    send(ctx, action="start", scope="all")
    assert send(ctx, action="start", scope="all").error_code == "JOB_OPEN"
    other, _up = setup(tmp_path / "other", Ehr([visit("301")]))
    other.ehr.user_pvids = ()
    assert send(other, action="start", scope="all").error_code == "USER_LIST_MISSING"


@pytest.mark.parametrize("row, expected", [
    ({"line_1": "Clinic", "line_2": "1 Main Way", "city": "Testville", "state": "OR", "zip": "90000", "phone": "(555) 010-0100",
      "fax": "(555) 010-0101"}, ("Clinic 1 Main Way  Testville, OR 90000", "(555) 010-0100  Fax: (555) 010-0101")),
    ({"line_1": "1 Main Way", "line_2": "", "city": "Testville", "state": "OR", "zip": "90000", "phone": "", "fax": ""},
     ("1 Main Way  Testville, OR 90000", "")),
    ({"line_1": "", "line_2": "", "city": "", "state": "OR", "zip": "", "phone": "", "fax": ""}, ("", ""))])
def test_clinic_lines_are_written_as_athenaflow_prints_them(row, expected):
    assert clinic_location(row) == Location(*expected)


def test_visits_at_the_same_time_are_always_in_the_same_order(tmp_path):
    orders = []
    for n, rows in enumerate(([visit("302"), visit("301")], [visit("301"), visit("302")])):
        ctx, up = setup(tmp_path / str(n), Ehr(rows))
        send(ctx, action="start", scope="all")
        work(ctx)
        orders.append([e["encounterId"] for e in encounters(up)])
    assert orders == [["301", "302"]] * 2


def test_problem_query_has_a_fixed_order_for_equal_dates():
    sql = (clinical_extract.SEGMENT_DIR / "EHR_S01_problems.sql").read_text(encoding="utf-8")
    assert sql.rstrip().endswith("ORDER BY pat.ehr_mrn, prb.is_active DESC, prb.ONSETDATE, prb.SPRID;")
