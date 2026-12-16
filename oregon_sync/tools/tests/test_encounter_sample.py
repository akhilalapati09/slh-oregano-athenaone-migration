"""Stage 3 review sample: which encounters to check by hand. Synthetic rows."""
import pytest

from oregon_sync.tools import encounter_sample as es


def line(i, pm=None, typ="Office Visit", date="03/14/2025 09:30", dob="01/01/1980", **over):
    base = {"document_id": str(i), "pm_id": pm or str(i), "document_type": typ, "date": date, "dob": dob, "sex": "Male",
            "department": "ONA", "note_kind": "SECTIONS", "status": "JSON", "empty_sections": "", "unplaced_characters": "0",
            "addenda": "0"}
    return {**base, **over}


@pytest.mark.parametrize("dob,date,group", [
    ("01/01/2015", "03/14/2025 09:30", "age 0-17"), ("03/15/2007", "03/14/2025 09:30", "age 0-17"),
    ("03/14/2007", "03/14/2025 09:30", "age 18-39"), ("01/01/1970", "03/14/2025 09:30", "age 40-64"),
    ("01/01/1950", "03/14/2025 09:30", "age 65-79"), ("01/01/1930", "03/14/2025 09:30", "age 80+"),
    ("", "03/14/2025 09:30", "age unknown")])
def test_age_group_is_the_age_on_the_visit_day(dob, date, group):
    assert group in es.traits(line(1, dob=dob, date=date))


def test_every_trait_is_covered_even_the_rare_ones():
    rows = [line(i) for i in range(200)] + [
        line(900, typ="Consult"), line(901, note_kind="ATTACHMENT"), line(902, addenda="1"), line(903, date="01/01/2004 08:00")]
    picked = {r["document_id"] for r in es.pick(rows, 20)}
    assert {"900", "901", "902", "903"} <= picked


def test_sample_has_the_asked_size_and_no_repeats():
    ids = [r["document_id"] for r in es.pick([line(i) for i in range(300)], 100)]
    assert len(ids) == len(set(ids)) == 100


def test_smaller_pool_gives_everything():
    assert len(es.pick([line(i) for i in range(5)], 100)) == 5


def test_sample_is_the_same_on_every_run_whatever_the_order():
    rows = [line(i, date=f"03/14/{2010 + i % 15} 09:30") for i in range(300)]
    assert {r["document_id"] for r in es.pick(rows, 50)} == {r["document_id"] for r in es.pick(rows[::-1], 50)}


def test_one_patient_does_not_fill_the_sample():
    rows = [line(i, pm="same") for i in range(100)] + [line(i) for i in range(200, 260)]
    assert sum(r["pm_id"] == "same" for r in es.pick(rows, 50)) <= es.MAX_PER_PATIENT


def test_failed_notes_are_not_sampled():
    assert es.pick([line(1, status="FAILED"), line(2)], 10)[0]["document_id"] == "2"


def test_years_are_spread_not_taken_from_the_largest_year():
    rows = [line(i, date="03/14/2026 09:30") for i in range(300)] + [
        line(1000 + y * 10 + i, date=f"03/14/{y} 09:30") for y in range(2007, 2026) for i in range(5)]
    years = [r["date"][6:10] for r in es.pick(rows, 80)]
    assert all(years.count(str(y)) >= 2 for y in range(2007, 2026))


def test_attached_file_pointers_do_not_crowd_out_written_notes():
    rows = [line(i, note_kind="ATTACHMENT", date=f"03/14/{2002 + i} 09:30") for i in range(24)] + [
        line(100 + i) for i in range(200)]
    assert sum(r["note_kind"] == "ATTACHMENT" for r in es.pick(rows, 100)) == es.MAX_POINTERS
