"""Unit tests for oregon_sync/tools/athena_clinical.py: EHR clinical extract CSVs (EHR_S00..S08) -> athena import files.
SYNTHETIC data only (made-up names, MRNs and codes); nothing here is a real patient.
   py -m pytest oregon_sync/tools/tests/test_athena_clinical.py -q"""
from __future__ import annotations

import csv
import gzip
import re
from pathlib import Path

import pytest

from oregon_sync.tools import athena_clinical as ac
from oregon_sync.tools.ona_scope import OnaScope

APP = Path(__file__).resolve().parents[3]
EXTRACT_SQL = APP / "sql" / "oregon_migration_queries" / "3_ehr_extract"
SPEC_DIR = Path(r"C:\Users\lovin\Akhil\Jobs\Nimbus\SpecFiles")

PAT = {"Record Number Category 1": "Legacy Patient ID", "Client Record Number 1": "PM900001", "Last Name": "TESTER",
       "First Name": "ALPHA", "DOB": "01/02/1980", "src_ehr_mrn": "E1001"}


def _row(**kw) -> dict[str, str]:
    """A synthetic input row: patient columns + the given columns (underscored keys written as athena names below)."""
    return {**PAT, **kw}


def problem(**kw) -> dict[str, str]:
    base = {"Sex": "F", "Problem Code Type": "SNOMED", "Problem Code": "1111111", "ICD-10 Codes": "Z99.1",
            "Start Date": "03/04/2015", "Status": "active", "Problem Note": "Test condition", "End Date": "",
            "Extraction Date": "11/30/2026", "src_problem_id": "1", "src_qualifier": "", "src_code": "",
            "src_stop_reason": "", "src_db_created": "03/05/2015 10:00", "src_db_updated": "03/06/2015 10:00",
            "src_entered_location": "", "src_signed_by": "", "include_flag": "Y", "exclude_reason": ""}
    return _row(**{**base, **kw})


def medication(**kw) -> dict[str, str]:
    base = {"Legal Sex": "F", "Medication Name": "TESTDRUG 10 MG", "Medication ID": "123456", "Concept Type": "RxNorm_ID",
            "Sig": "1 daily", "Fill Date": "", "Start Date": "05/06/2018", "Stop Date": "", "Stop Reason": "",
            "Status": "1", "Note": "", "Extraction Date": "11/30/2026", "src_medication_id": "7", "src_stop_reason": "",
            "src_med_category": "", "src_db_created": "05/06/2018 09:00", "src_entered_location": "",
            "src_signed_by": "", "include_flag": "Y", "exclude_reason": ""}
    return _row(**{**base, **kw})


def allergy(**kw) -> dict[str, str]:
    base = {"Legal Sex": "F", "Allergy Code": "12345678901", "Allergy Concept Type": "NDC", "Allergy Name": "TESTALLERGEN",
            "Onset Date": "07/08/2010", "Allergy Status": "1", "Notes": "hives", "Extraction Date": "11/30/2026",
            "Allergy Reaction 1": "", "Allergy Reaction Severity 1": "", "src_allergy_id": "3", "src_allergy_class": "",
            "src_snomed": "", "src_reaction_flags": "", "src_approx_onset": "", "src_stop_reason": "", "src_stop_date": "",
            "src_db_created": "07/08/2010 08:00", "include_flag": "Y", "exclude_reason": ""}
    return _row(**{**base, **kw})


def immunization(**kw) -> dict[str, str]:
    base = {"Legal Sex": "F", "Genus ID": "08", "Genus Name": "TESTVAX", "Concept Type": "CVX",
            "Administered Date": "09/10/2011", "Vaccinator": "", "Route": "IM", "Vaccine Site": "L deltoid", "Lot Number": "L1",
            "Manufacturer of the Vaccine": "", "Expiration Date": "", "Extraction Date": "11/30/2026", "Amount": "0.5",
            "Units": "mL", "Date on VIS": "", "VIS Given": "", "src_immunization_id": "4", "src_historical": "N",
            "src_signed": "Y", "src_db_created": "09/10/2011 11:00", "src_signed_date": "", "src_was_given": "Y",
            "include_flag": "Y", "exclude_reason": ""}
    return _row(**{**base, **kw})


def vital(**kw) -> dict[str, str]:
    base = {"Legal Sex": "F", "Vital Name": "Weight", "Value": "150.0", "Units": "lb", "Date Recorded": "02/03/2020",
            "Time Recorded": "10:15", "src_obs_name": "WEIGHT", "src_obs_id": "5", "src_db_created": "", "include_flag": "Y",
            "exclude_reason": ""}
    return _row(**{**base, **kw})


def social(**kw) -> dict[str, str]:
    base = {"Legal Sex": "F", "Section Name": "SOCIALHISTORY", "Notes": "Smoking status: never", "Note Date": "04/05/2019",
            "src_obs_name": "SMOK STATUS", "src_obs_id": "6"}
    return _row(**{**base, **kw})


def family(**kw) -> dict[str, str]:
    base = {"Legal Sex": "F", "Section Name": "FAMILYHISTORY", "Notes": "Mother: test disease", "Note Date": "06/07/2016",
            "src_table": "FAMILYHEALTHHISTORY", "src_id": "8"}
    return _row(**{**base, **kw})


def surgery(**kw) -> dict[str, str]:
    base = {"Sex": "F", "Procedure Code Type": "SNOMED", "Procedure": "2222222", "Surgery Date": "08/09/2005",
            "Note": "Test procedure", "src_ehr_mrn": "E1001", "src_problem_id": "9", "src_approx_date": "",
            "src_source": "PROBLEM S/P",
            "include_flag": "Y", "exclude_reason": ""}
    return _row(**{**base, **kw})


def scope(**kw) -> dict[str, str]:
    base = {"Middle Name": "", "Legal Sex": "F", "src_ehr_pid": "1", "src_ehr_status": "A", "src_live_charts_for_pm_id": "1",
            "src_nkda": "N", "src_home_location": "ALL", "home_location_expected": "Y", "src_responsible_provider": "",
            "restricted_chart": "N", "other_id_spaces": "", "chart_merges": "0", "src_last_signed_document": ""}
    return _row(**{**base, **kw})


def run(key: str, row: dict[str, str]) -> ac.Outcome:
    return ac.classify(key, row)


# ---------- spec headers
@pytest.mark.skipif(not SPEC_DIR.exists(), reason="athena spec folder not on this machine")
@pytest.mark.parametrize("target", sorted(ac.SPEC_HEADERS))
def test_spec_header_constants_match_the_workbooks(target):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.load_workbook(SPEC_DIR / ac.SPEC_FILES[target], read_only=True, data_only=True)
    rows = list(wb[f"Headers - {target}"].iter_rows(values_only=True))
    assert tuple(v for v in rows[1] if v is not None) == ac.SPEC_HEADERS[target]


def _sql_columns(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8").split("-- Query B")[0]
    cols = set(re.findall(r'AS "([^"]+)"', text)) | set(re.findall(r"\bAS ([a-z_]+)\b", text))
    return cols | set(re.findall(r"\bfhx\.(src_\w+)", text))


@pytest.mark.parametrize("key", sorted(ac.QUERIES))
def test_required_columns_exist_in_the_extract_sql(key):
    stem = re.sub(r"_[A-H]$", "", key)
    assert set(ac.QUERIES[key].required) <= _sql_columns(EXTRACT_SQL / f"{stem}.sql")


# ---------- common rules
def test_blank_ehr_mrn_is_excluded_no_ehr_id():
    out = run("EHR_S01_problems", problem(src_ehr_mrn="  "))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "NO_EHR_ID")


def test_match_key_is_legacy_ehr_id_and_ehr_mrn():
    out = run("EHR_S01_problems", problem())
    row = ac.spec_row("Problems", ac.patient_of(problem()), out.data)
    assert row["Record Number Category 1"] == "Legacy EHR ID" and row["Client Record Number 1"] == "E1001"
    assert row["Last Name"] == "TESTER" and row["Sex"] == "F" and row["DOB"] == "01/02/1980"
    assert list(row) == list(ac.PROBLEMS_HEADERS)


def test_numeric_mrn_from_the_database_loses_a_trailing_point_zero():
    assert ac.patient_of(problem(src_ehr_mrn="12345.0"))["mrn"] == "12345"


def test_spec_row_rejects_columns_not_in_the_spec():
    with pytest.raises(KeyError):
        ac.spec_row("Problems", ac.patient_of(problem()), {"src_code": "x"})


def test_structured_cells_lose_tabs_and_line_breaks():
    out = run("EHR_S01_problems", problem(**{"Problem Note": "a\tb\r\nc"}))
    assert out.data["Problem Note"] == "a b c"


# ---------- basics filter (raw pull, filtered here - client 12/02-12/03)
@pytest.mark.parametrize("name", sorted(ac.SOCIAL_BASICS))
def test_basic_social_history_item_becomes_a_note(name):
    out = run("EHR_S06_social_history_A", social(src_obs_name=name))
    assert out.kind == ac.NOTE and out.note.section == "SOCIALHISTORY"


@pytest.mark.parametrize("name", ["CAFF_AMT", "EXERCISE", "CAGE SA#4", "EDUCA LEVEL", "smok status "])
def test_social_history_item_outside_the_basics_is_not_migrated(name):
    out = run("EHR_S06_social_history_A", social(src_obs_name=name))
    expected = ac.NOTE if name.strip().upper() in ac.SOCIAL_BASICS else ac.EXCLUDED
    assert out.kind == expected
    if expected == ac.EXCLUDED:
        assert out.reason == "SOCIAL_NOT_BASIC" and "SOC_BASICS_ONLY" in out.defaults


def test_surgical_observation_outside_the_basics_is_not_migrated():
    out = run("EHR_S08_surgical_history", surgery(src_source="OBS CHOLECYSTECT", include_flag="N",
                                                  exclude_reason="observation - Notesfield SURGICALHISTORY"))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "SURGICAL_NOT_BASIC") and "SRG_BASICS_ONLY" in out.defaults


@pytest.mark.parametrize("source", ["OBS PAST SURG HX", "OBS DATEOFSURG"])
def test_basic_surgical_observation_becomes_a_note(source):
    out = run("EHR_S08_surgical_history", surgery(src_source=source, include_flag="N", **{"Procedure Code Type": ""},
                                                  exclude_reason="observation - Notesfield SURGICALHISTORY"))
    assert out.kind == ac.NOTE and out.note.section == "SURGICALHISTORY"


def test_status_post_problem_is_always_kept():
    assert run("EHR_S08_surgical_history", surgery(src_source="PROBLEM S/P")).kind == ac.STRUCTURED


# ---------- S01 problems
def test_problem_with_snomed_is_structured_snomed_with_icd10_alongside():          # as the 09/2026 Problems load
    out = run("EHR_S01_problems", problem())
    assert out.kind == ac.STRUCTURED and out.target == "Problems"
    assert (out.data["Problem Code Type"], out.data["Problem Code"]) == ("SNOMED", "1111111")
    assert out.data["ICD-10 Codes"] == "Z99.1" and "PRB_CODE_SNOMED" in out.defaults


def test_problem_with_icd10_only_is_structured_icd10():
    out = run("EHR_S01_problems", problem(**{"Problem Code Type": "ICD-10", "Problem Code": "Z99.1"}))
    assert out.kind == ac.STRUCTURED and out.data["Problem Code Type"] == "ICD-10" and "PRB_CODE_ICD10" in out.defaults


def test_uncoded_problem_goes_to_problemlist_note():
    out = run("EHR_S01_problems", problem(**{"Problem Code Type": "", "Problem Code": "", "ICD-10 Codes": "",
                                             "include_flag": "N", "exclude_reason": "uncoded - Notesfield PROBLEMLIST"}))
    assert out.kind == ac.NOTE and out.note.section == "PROBLEMLIST" and "Test condition" in out.note.text
    assert "PRB_UNCODED_NOTE" in out.defaults


@pytest.mark.parametrize("qualifier", ["R/O", "r/o", "Rule out", "ruled out", "? of", "Question of"])
def test_rule_out_problem_is_not_migrated(qualifier):
    """Client 12/02: ruled out - NO, don't migrate."""
    out = run("EHR_S01_problems", problem(src_qualifier=qualifier, **{"Problem Note": f"{qualifier} migraine test"}))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "PROBLEM_RULED_OUT") and "PRB_RULED_OUT_EXCLUDED" in out.defaults


@pytest.mark.parametrize("qualifier", ["Hx of", "HXOF", "History of", "H/O"])
def test_history_of_problem_is_a_structured_active_problem(qualifier):
    """Client 12/02: history of - YES, migrate as active."""
    out = run("EHR_S01_problems", problem(src_qualifier=qualifier, **{"Problem Note": f"{qualifier} test"}))
    assert out.kind == ac.STRUCTURED and out.target == "Problems" and out.data["Status"] == "active"
    assert out.data["Problem Note"] == f"{qualifier} test" and "PRB_HISTORY_OF_STRUCTURED" in out.defaults


def test_inactive_history_of_problem_stays_inactive():
    """Client 12/02: inactive problems - YES, as inactive (wins over 'history of = active')."""
    out = run("EHR_S01_problems", problem(src_qualifier="Hx of", Status="inactive", **{"End Date": "01/01/2020"}))
    assert out.kind == ac.STRUCTURED and out.data["Status"] == "inactive"


def test_uncoded_history_of_problem_goes_to_problemlist_note():
    out = run("EHR_S01_problems", problem(src_qualifier="Hx of", **{"Problem Code Type": "", "Problem Code": "",
                                          "ICD-10 Codes": "", "include_flag": "N",
                                          "exclude_reason": "uncoded - Notesfield PROBLEMLIST"}))
    assert out.kind == ac.NOTE and out.note.section == "PROBLEMLIST" and "PRB_UNCODED_NOTE" in out.defaults


@pytest.mark.parametrize("qualifier", ["Sx of", "Symptoms of", "Hosp for", "Hospitalized for", "Risk of"])
def test_other_history_qualifiers_still_go_to_past_medical_history_note(qualifier):
    out = run("EHR_S01_problems", problem(src_qualifier=qualifier, **{"Problem Note": f"{qualifier} test"}))
    assert out.kind == ac.NOTE and out.note.section == "PASTMEDICALHISTORY" and qualifier in out.note.text
    assert "PRB_HISTORY_NOTE" in out.defaults


def test_dx_of_qualifier_stays_structured():
    assert run("EHR_S01_problems", problem(src_qualifier="Dx of")).kind == ac.STRUCTURED


def test_unknown_qualifier_is_never_a_structured_problem():
    out = run("EHR_S01_problems", problem(src_qualifier="Zz of"))
    assert out.kind == ac.NOTE and out.note.section == "PROBLEMLIST" and "PRB_QUALIFIER_UNKNOWN_NOTE" in out.defaults


@pytest.mark.parametrize(("qualifier", "reason"), [("S/P", "DUPLICATE_OF_S08"), ("Fh of", "DUPLICATE_OF_S07")])
def test_status_post_and_family_history_problems_are_not_double_loaded(qualifier, reason):
    out = run("EHR_S01_problems", problem(src_qualifier=qualifier))
    assert (out.kind, out.reason) == (ac.EXCLUDED, reason)


def test_inactive_problem_stays_structured_with_its_status():
    out = run("EHR_S01_problems", problem(Status="inactive", **{"End Date": "01/01/2020"}))
    assert out.kind == ac.STRUCTURED and out.data["Status"] == "inactive" and out.data["End Date"] == "01/01/2020"
    assert "PRB_INACTIVE_STRUCTURED" in out.defaults


@pytest.mark.parametrize("change", [{}, {"Problem Code": "", "Problem Code Type": ""}, {"src_qualifier": "Sx of"}])
def test_removed_problem_is_not_migrated_in_any_form(change):                        # C6, 12/16
    out = run("EHR_S01_problems", problem(**{**change, "Status": "resolved", "src_stop_reason": "S", "include_flag": "ASK",
                                             "exclude_reason": "removed from the list - waiting for client decision"}))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "PROBLEM_REMOVED") and "PRB_REMOVED_EXCLUDED" in out.defaults


def test_inactive_problem_without_an_end_date_gets_the_date_it_was_last_changed():   # C5, 12/16
    out = run("EHR_S01_problems", problem(Status="inactive", src_db_updated="02/03/2021 08:15"))
    assert out.data["End Date"] == "02/03/2021" and "PRB_END_DATE_LAST_CHANGED" in out.defaults


def test_a_recorded_end_date_and_an_active_problem_are_left_alone():
    ended = run("EHR_S01_problems", problem(Status="inactive", src_db_updated="02/03/2021 08:15", **{"End Date": "01/01/2020"}))
    active = run("EHR_S01_problems", problem(src_db_updated="02/03/2021 08:15"))
    assert (ended.data["End Date"], active.data["End Date"]) == ("01/01/2020", "")


def test_removed_ruled_out_problem_is_not_migrated():
    out = run("EHR_S01_problems", problem(Status="inactive", src_stop_reason="O", include_flag="ASK",
                                          exclude_reason="ruled out - waiting for client decision"))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "PROBLEM_RULED_OUT") and "PRB_RULED_OUT_EXCLUDED" in out.defaults


def test_structured_problem_failing_validation_goes_to_its_note():
    out = run("EHR_S01_problems", problem(**{"Start Date": "2015-03-04"}))
    assert out.kind == ac.NOTE and out.note.section == "PROBLEMLIST" and out.reason == "INVALID_START_DATE"
    assert "VALIDATION_TO_NOTE" in out.defaults


def test_active_problem_with_end_date_fails_validation():
    out = run("EHR_S01_problems", problem(**{"End Date": "01/01/2020"}))
    assert out.kind == ac.NOTE and out.reason == "ACTIVE_WITH_END_DATE"


# ---------- S02 medications
def test_coded_medication_is_structured_and_status_is_normalised():
    out = run("EHR_S02_medications", medication(Status="0.0", **{"Stop Date": "01/01/2019"}, src_stop_reason="D"))
    assert out.kind == ac.STRUCTURED and out.target == "Medication" and out.data["Status"] == "0"
    assert out.data["Stop Reason"] == "" and {"MED_RXNORM", "MED_INACTIVE", "MED_STOP_REASON_BLANK"} <= set(out.defaults)


@pytest.mark.parametrize(("status", "stem"), [("0", "Medication_1_historical"), ("1", "Medication_2_active")])
def test_medications_split_into_historical_and_active_files(status, stem):            # athena spec: historical first
    out = run("EHR_S02_medications", medication(Status=status))
    assert ac.file_of(out.target, out.data) == stem and ac.OUTPUT_FILES[stem] == "Medication"


def test_output_files_list_historical_medications_before_active():
    stems = list(ac.OUTPUT_FILES)
    assert stems.index("Medication_1_historical") < stems.index("Medication_2_active")
    assert "Medication" not in stems and set(ac.OUTPUT_FILES.values()) == set(ac.STRUCTURED_TARGETS)


def test_uncoded_medication_goes_to_medicationlist_note():
    out = run("EHR_S02_medications", medication(**{"Medication ID": "", "Concept Type": ""}, include_flag="N",
                                                exclude_reason="uncoded - Notesfield MEDICATIONLIST"))
    assert out.kind == ac.NOTE and out.note.section == "MEDICATIONLIST" and "TESTDRUG 10 MG" in out.note.text


def test_supply_goes_to_medicationlist_note():
    out = run("EHR_S02_medications", medication(src_med_category="N", include_flag="N",
                                                exclude_reason="supply / equipment - Notesfield MEDICATIONLIST"))
    assert out.kind == ac.NOTE and "MED_SUPPLY_NOTE" in out.defaults


def test_medication_entered_in_error_is_excluded():
    out = run("EHR_S02_medications", medication(include_flag="N", exclude_reason="removed - entered in error"))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "ENTERED_IN_ERROR")


def test_medication_with_unsupported_concept_type_goes_to_note():
    out = run("EHR_S02_medications", medication(**{"Concept Type": "GPI"}))
    assert out.kind == ac.NOTE and out.reason == "INVALID_CONCEPT_TYPE"


# ---------- S03 allergies (+ S00 NKDA)
def test_coded_allergy_is_structured_with_reaction_flags_in_notes():
    out = run("EHR_S03_allergies", allergy(src_reaction_flags="Rash, GI"))
    assert out.kind == ac.STRUCTURED and out.target == "Allergies"
    assert out.data["Notes"] == "hives | Reactions (legacy): Rash, GI" and "ALG_REACTION_FLAGS_IN_NOTES" in out.defaults


def test_uncoded_allergy_goes_to_allergy_note():
    out = run("EHR_S03_allergies", allergy(**{"Allergy Code": "", "Allergy Concept Type": ""}, include_flag="N",
                                           exclude_reason="non-drug or uncoded - Notesfield ALLERGY"))
    assert out.kind == ac.NOTE and out.note.section == "ALLERGY" and "ALG_UNCODED_NOTE" in out.defaults


def test_removed_allergy_is_not_migrated():                                        # client decision #25
    out = run("EHR_S03_allergies", allergy(**{"Allergy Status": "0"}, include_flag="ASK",
                                           exclude_reason="removed from the list - waiting for client decision"))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "ALLERGY_REMOVED") and "ALG_REMOVED_EXCLUDED" in out.defaults


@pytest.mark.parametrize("flag", ["Y", "y", "1", "1.0"])
def test_nkda_flag_becomes_an_allergy_note(flag):
    out = run("EHR_S00_patient_scope", scope(src_nkda=flag))
    assert out.kind == ac.NOTE and out.note.section == "ALLERGY" and "No known drug allergies" in out.note.text
    assert "ALG_NKDA_NOTE" in out.defaults


def test_scope_row_without_nkda_carries_no_clinical_data():
    out = run("EHR_S00_patient_scope", scope())
    assert (out.kind, out.reason) == (ac.EXCLUDED, "SCOPE_ROW_NO_CLINICAL_DATA")


# ---------- S04 immunizations
def test_given_vaccine_with_cvx_and_date_is_structured():
    out = run("EHR_S04_immunizations", immunization())
    assert out.kind == ac.STRUCTURED and out.target == "Immunization" and out.data["Genus ID"] == "08"


def test_status_unknown_vaccine_goes_to_vaccinelist_without_a_status_label():         # client decision #26
    out = run("EHR_S04_immunizations", immunization(src_was_given="U", include_flag="N",
                                                    exclude_reason="given status unknown - review"))
    assert out.kind == ac.NOTE and out.note.section == "VACCINELIST" and out.note.label == "Vaccine"
    assert "unknown" not in out.note.text.lower() and "IMM_STATUS_UNKNOWN_NOTE" in out.defaults


@pytest.mark.parametrize(("historical", "want"), [("Y", ""), ("N", "TESTNURSE, A")])
def test_vaccinator_is_blank_on_patient_reported_doses_only(historical, want):       # C4, 12/16
    out = run("EHR_S04_immunizations", immunization(Vaccinator="TESTNURSE, A", src_historical=historical))
    assert out.data["Vaccinator"] == want and ("IMM_VACCINATOR_BLANK" in out.defaults) == (historical == "Y")


def test_vaccine_route_site_and_units_are_sent_as_athena_values():                   # C3, 12/14
    out = run("EHR_S04_immunizations", immunization(Route="SC", Units="cc", **{"Vaccine Site": "left thigh"}))
    assert (out.data["Route"], out.data["Vaccine Site"], out.data["Units"], out.data["Amount"]) == ("SQ", "THIGH, L", "mL", "0.5")
    assert not out.also_note and "IMM_CROSSWALK" in out.defaults


def test_vaccine_value_without_an_athena_match_is_blank_and_kept_in_the_note():
    out = run("EHR_S04_immunizations", immunization(Route="G-tube", Units="", **{"Vaccine Site": "L leg"}))
    assert (out.data["Route"], out.data["Vaccine Site"], out.data["Units"], out.data["Amount"]) == ("", "", "", "")
    assert out.kind == ac.STRUCTURED and out.also_note and out.note.section == "VACCINELIST"
    assert all(t in out.note.text for t in ("route: G-tube", "site: L leg", "amount: 0.5"))
    assert "IMM_UNMAPPED_TO_NOTE" in out.defaults


def test_build_writes_the_vaccine_row_and_its_unmapped_detail_note(tmp_path):
    folder = tmp_path / "a"
    _write(folder, "EHR_S04_immunizations", [immunization(**{"Vaccine Site": "L leg"}), immunization(src_immunization_id="5")])
    out = tmp_path / "out"
    ac.build([folder], out)
    assert len(_read(out / "Immunization.csv")) == 2
    notes = _read(out / "Notesfield.csv")
    assert len(notes) == 1 and "site: L leg" in notes[0]["Notes"] and "\n" not in notes[0]["Notes"]
    assert [k["source_id"] for k in _read(out / "baseline_keys.csv") if k["file"] == "Notesfield.csv"] == ["4"]


@pytest.mark.parametrize(("change", "label", "default"), [
    ({"src_was_given": "N", "include_flag": "N", "exclude_reason": "not given / declined - Notesfield VACCINELIST"},
     "not given", "IMM_NOT_GIVEN_NOTE"),
    ({"Genus ID": "", "Concept Type": "", "include_flag": "N", "exclude_reason": "no CVX code - Notesfield VACCINELIST"},
     "no vaccine code", "IMM_NO_CODE_NOTE"),
    ({"Administered Date": ""}, "no administered date", "IMM_NO_DATE_NOTE"),
])
def test_vaccines_that_cannot_be_structured_go_to_vaccinelist(change, label, default):
    out = run("EHR_S04_immunizations", immunization(**change))
    assert out.kind == ac.NOTE and out.note.section == "VACCINELIST" and label in out.note.label
    assert default in out.defaults


# ---------- S05 vitals
def test_weight_unit_and_trailing_zero_are_normalised():
    out = run("EHR_S05_vitals_A", vital())
    assert out.kind == ac.STRUCTURED and out.target == "Vitals"
    assert (out.data["Value"], out.data["Units"]) == ("150", "lbs")
    assert {"VIT_UNIT_NORMALISED", "VIT_VALUE_TRAILING_ZERO"} <= set(out.defaults)


def test_blood_pressure_passes():
    out = run("EHR_S05_vitals_A", vital(**{"Vital Name": "Blood Pressure", "Value": "120/80", "Units": "mmHg"}))
    assert out.kind == ac.STRUCTURED and out.data["Value"] == "120/80"


def test_vital_name_outside_athena_list_is_excluded_not_mappable():
    out = run("EHR_S05_vitals_A", vital(**{"Vital Name": "Grip Strength"}))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "VITAL_NOT_MAPPABLE")


def test_non_numeric_vital_is_excluded():
    out = run("EHR_S05_vitals_A", vital(Value="refused", include_flag="N",
                                        exclude_reason="value not numeric / BP half missing"))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "VITAL_VALUE_NOT_NUMERIC")


def test_temperature_with_unknown_unit_is_excluded():
    out = run("EHR_S05_vitals_A", vital(**{"Vital Name": "Temperature", "Value": "98.6", "Units": "kelvin"}))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "VITAL_UNIT_INVALID")


@pytest.mark.parametrize(("unit", "want"), [("deg F", "F"), ("°F", "F"), ("F", "F"), ("C", "C"), ("degC", "C")])
def test_temperature_units(unit, want):
    out = run("EHR_S05_vitals_A", vital(**{"Vital Name": "Temperature", "Value": "37", "Units": unit}))
    assert out.data["Units"] == want


def test_vital_without_date_is_excluded():
    out = run("EHR_S05_vitals_A", vital(**{"Date Recorded": ""}))
    assert (out.kind, out.reason) == (ac.EXCLUDED, "MISSING_DATE_RECORDED")


# ---------- S06 / S07 / S08
def test_social_and_family_history_are_notes():
    s = run("EHR_S06_social_history_A", social())
    f = run("EHR_S07_family_history", family())
    assert (s.kind, s.note.section, s.note.date) == (ac.NOTE, "SOCIALHISTORY", "04/05/2019")
    assert (f.kind, f.note.section) == (ac.NOTE, "FAMILYHISTORY")


def test_snomed_surgery_is_structured_and_uncoded_goes_to_note():
    s = run("EHR_S08_surgical_history", surgery())
    u = run("EHR_S08_surgical_history", surgery(**{"Procedure Code Type": "", "Procedure": "Test procedure"},
                                                include_flag="N",
                                                exclude_reason="no SNOMED code - Notesfield SURGICALHISTORY"))
    assert s.kind == ac.STRUCTURED and s.target == "Surgicalhistory" and s.data["Procedure"] == "2222222"
    assert u.kind == ac.NOTE and u.note.section == "SURGICALHISTORY" and "Test procedure" in u.note.text


# ---------- note composition
def _item(date, text, kind="", label="Problem"):
    return ac.NoteItem("PROBLEMLIST", date, kind, label, text)


def test_note_lists_items_newest_first_one_per_line_with_dates():
    text, note_date, cut = ac.compose_note([_item("01/01/2010", "old"), _item("", "undated"),
                                            _item("05/05/2020", "new"), _item("03/03/2015", "mid", kind="entered")],
                                           fallback_date="11/30/2026")
    assert text.split("\n") == ["05/05/2020 Problem: new", "03/03/2015 (entered) Problem: mid",
                                "01/01/2010 Problem: old", "date unknown Problem: undated"]
    assert (note_date, cut) == ("05/05/2020", False)


def test_note_date_falls_back_when_no_item_is_dated():
    _, note_date, _ = ac.compose_note([_item("", "x")], fallback_date="11/30/2026")
    assert note_date == "11/30/2026"


def test_note_without_any_date_and_no_fallback_fails_loud():
    with pytest.raises(ac.BuildError) as err:
        ac.compose_note([_item("", "x")], fallback_date=None)
    assert err.value.code == "NO_NOTE_DATE"


def test_long_note_keeps_whole_newest_lines_and_ends_with_marker():
    items = [_item(f"01/01/{2000 + i}", "x" * 90) for i in range(100)]
    text, note_date, cut = ac.compose_note(items, fallback_date=None)
    lines = text.split("\n")
    assert cut and len(text) <= 4000 and note_date == "01/01/2099"
    assert lines[0].startswith("01/01/2099") and all(len(x) == len(lines[0]) for x in lines[:-1])
    assert lines[-1] == f"[list shortened: {100 - (len(lines) - 1)} more items in the legacy record]"


def test_single_huge_item_is_cut_to_fit():
    text, _, cut = ac.compose_note([_item("01/01/2001", "y" * 5000), _item("01/01/2000", "z")], fallback_date=None)
    assert cut and len(text) <= 4000 and text.endswith("[list shortened: 1 more items in the legacy record]")


def test_note_text_is_one_line_per_item():
    text, _, _ = ac.compose_note([_item("01/01/2001", "a\nb\tc")], fallback_date=None)
    assert text == "01/01/2001 Problem: a b c"


# ---------- end to end
COLUMNS = {
    "EHR_S00_patient_scope": list(scope()), "EHR_S01_problems": list(problem()), "EHR_S02_medications": list(medication()),
    "EHR_S03_allergies": list(allergy()), "EHR_S04_immunizations": list(immunization()), "EHR_S05_vitals_A": list(vital()),
    "EHR_S06_social_history_A": list(social()), "EHR_S07_family_history": list(family()),
    "EHR_S08_surgical_history": list(surgery()),
}


def _write(folder: Path, key: str, rows: list[dict], gz: bool = False) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{key}.csv{'.gz' if gz else ''}"
    opener = gzip.open if gz else open
    with opener(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(COLUMNS[key])
        w.writerows([r.get(c, "") for c in COLUMNS[key]] for r in rows)


def _batches(tmp_path: Path) -> list[Path]:
    a, b = tmp_path / "batch1", tmp_path / "batch2"
    p2 = {"src_ehr_mrn": "E2002", "Last Name": "SAMPLE", "First Name": "BETA"}
    _write(a, "EHR_S00_patient_scope", [scope(src_nkda="Y"), scope(src_ehr_mrn="")])
    _write(a, "EHR_S01_problems", [
        problem(), problem(**{"Problem Code Type": "", "Problem Code": "", "include_flag": "N",
                              "exclude_reason": "uncoded - Notesfield PROBLEMLIST", "Problem Note": "uncoded one"}),
        problem(src_qualifier="R/O", **{"Problem Note": "R/O second", "Start Date": "01/01/2021"}),
        problem(src_qualifier="Hx of", **{"Problem Note": "Hx of third"})], gz=True)
    _write(a, "EHR_S03_allergies", [allergy(**{"Allergy Code": "", "Allergy Concept Type": "", "include_flag": "N",
                                               "exclude_reason": "non-drug or uncoded - Notesfield ALLERGY"})])
    _write(a, "EHR_S05_vitals_A", [vital(), vital(Value="refused", include_flag="N",
                                                 exclude_reason="value not numeric / BP half missing")])
    (a / "EHR_S05_vitals_B.csv").write_text("HDID,NAME\n1,WEIGHT\n", encoding="utf-8")   # lookup: ignored
    _write(b, "EHR_S02_medications", [medication(**p2), medication(**p2, **{"Medication ID": "", "Concept Type": ""},
                                                                    include_flag="N",
                                                                    exclude_reason="uncoded - Notesfield MEDICATIONLIST")])
    _write(b, "EHR_S04_immunizations", [immunization(**p2), immunization(**p2, src_was_given="U")])
    _write(b, "EHR_S06_social_history_A", [social(**p2), social(**p2, **{"Note Date": "01/01/2022",
                                                                          "Notes": "Smoking status: former"})])
    _write(b, "EHR_S07_family_history", [family(**p2)])
    _write(b, "EHR_S08_surgical_history", [surgery(**p2)])
    return [a, b]


def _read(path: Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def test_build_writes_every_spec_file_with_exact_headers(tmp_path):
    out = tmp_path / "out"
    ac.build(_batches(tmp_path), out)
    for stem, target in ac.OUTPUT_FILES.items():
        with open(out / f"{stem}.csv", encoding="utf-8", newline="") as fh:
            header = next(csv.reader(fh))
        assert tuple(header) == ac.SPEC_HEADERS[target]
        assert not any(h.startswith("src_") or h in ("include_flag", "exclude_reason") for h in header)
    assert not (out / ac.STAGING).exists()


def test_build_routes_rows_and_writes_one_note_per_patient_section(tmp_path):
    out = tmp_path / "out"
    ac.build(_batches(tmp_path), out)
    assert len(_read(out / "Problems.csv")) == 2 and len(_read(out / "Medication_2_active.csv")) == 1   # + Hx of
    assert not _read(out / "Medication_1_historical.csv") and not (out / "Medication.csv").exists()
    assert len(_read(out / "Vitals.csv")) == 1 and len(_read(out / "Immunization.csv")) == 1
    assert len(_read(out / "Surgicalhistory.csv")) == 1 and len(_read(out / "Allergies.csv")) == 0
    notes = _read(out / "Notesfield.csv")
    keys = [(n["Client Record Number 1"], n["Section Name"]) for n in notes]
    assert len(keys) == len(set(keys))
    assert sorted(keys) == sorted([("E1001", "ALLERGY"), ("E1001", "PROBLEMLIST"),
                                   ("E2002", "MEDICATIONLIST"), ("E2002", "VACCINELIST"), ("E2002", "SOCIALHISTORY"),
                                   ("E2002", "FAMILYHISTORY")])
    by = {(n["Client Record Number 1"], n["Section Name"]): n for n in notes}
    assert "Problem: uncoded one" in by[("E1001", "PROBLEMLIST")]["Notes"]
    assert "R/O second" not in by[("E1001", "PROBLEMLIST")]["Notes"]                  # ruled out: not migrated
    assert by[("E2002", "SOCIALHISTORY")]["Notes"].split("\n")[0] == "01/01/2022 Social history: Smoking status: former"
    allergy_note = by[("E1001", "ALLERGY")]["Notes"].split("\n")
    assert allergy_note[-1] == "date unknown Allergy: No known drug allergies (legacy chart flag)"
    assert all(n["Record Number Category 1"] == "Legacy EHR ID" for n in notes)


def test_reconciliation_invariant_and_no_patient_data_in_reports(tmp_path):
    out = tmp_path / "out"
    ac.build(_batches(tmp_path), out)
    rec = _read(out / "reconciliation.csv")
    count = {(r["scope"], r["name"], r["metric"], r["reason"]): int(r["count"]) for r in rec}
    inputs = {r["name"] for r in rec if r["scope"] == "input"}
    assert len(inputs) == 9
    for name in inputs:
        total = count[("input", name, "rows_in", "")]
        parts = sum(count.get(("input", name, m, ""), 0) for m in ("structured", "to_notes", "excluded"))
        assert total == parts
    assert count[("input", "EHR_S00_patient_scope", "excluded_by_reason", "NO_EHR_ID")] == 1
    assert count[("input", "EHR_S05_vitals_A", "excluded_by_reason", "VITAL_VALUE_NOT_NUMERIC")] == 1
    assert count[("input", "EHR_S01_problems", "excluded_by_reason", "PROBLEM_RULED_OUT")] == 1
    assert count[("output", "Notesfield.csv", "notes_written", "")] == 6
    defaults = _read(out / "defaults.csv")
    assert list(defaults[0]) == ["id", "data_type", "rule", "reason", "rows_affected", "if_ona_decides_otherwise"]
    affected = {d["id"]: int(d["rows_affected"]) for d in defaults}
    assert affected["PRB_RULED_OUT_EXCLUDED"] == 1 and affected["PRB_HISTORY_OF_STRUCTURED"] == 1
    assert affected["IMM_STATUS_UNKNOWN_NOTE"] == 1
    assert affected["ALG_NKDA_NOTE"] == 1 and set(affected) == {d.id for d in ac.DEFAULTS}
    for report in ("reconciliation.csv", "defaults.csv"):
        text = (out / report).read_text(encoding="utf-8")
        assert not any(s in text for s in ("TESTER", "SAMPLE", "E1001", "E2002", "01/02/1980", "TESTDRUG"))


def test_build_is_byte_identical_on_rerun(tmp_path):
    folders = _batches(tmp_path)
    ac.build(folders, tmp_path / "o1")
    ac.build(folders, tmp_path / "o2")
    for f in sorted(p.name for p in (tmp_path / "o1").iterdir()):
        assert (tmp_path / "o1" / f).read_bytes() == (tmp_path / "o2" / f).read_bytes(), f


def test_patient_in_two_batches_is_an_error_and_nothing_is_written(tmp_path):
    folders = _batches(tmp_path)
    _write(folders[1], "EHR_S08_surgical_history", [surgery()])          # E1001 is in batch1 already
    with pytest.raises(ac.BuildError) as err:
        ac.build(folders, tmp_path / "out")
    assert err.value.code == "PATIENT_IN_TWO_BATCHES" and "1 patient" in str(err.value)
    assert "E1001" not in str(err.value)
    assert not (tmp_path / "out" / "Problems.csv").exists() and not (tmp_path / "out" / ac.STAGING).exists()


def test_same_query_in_two_batches_is_concatenated(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _write(a, "EHR_S08_surgical_history", [surgery()])
    _write(b, "EHR_S08_surgical_history", [surgery(src_ehr_mrn="E3003")])
    ac.build([a, b], tmp_path / "out")
    assert [r["Client Record Number 1"] for r in _read(tmp_path / "out" / "Surgicalhistory.csv")] == ["E1001", "E3003"]


def test_missing_columns_are_reported_by_name(tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    (folder / "EHR_S08_surgical_history.csv").write_text("src_ehr_mrn,Procedure\nE1,x\n", encoding="utf-8")
    with pytest.raises(ac.BuildError) as err:
        ac.build([folder], tmp_path / "out")
    assert err.value.code == "MISSING_COLUMNS" and "Procedure Code Type" in str(err.value)


def test_csv_and_gz_of_the_same_query_in_one_folder_is_refused(tmp_path):
    folder = tmp_path / "a"
    _write(folder, "EHR_S08_surgical_history", [surgery()])
    _write(folder, "EHR_S08_surgical_history", [surgery()], gz=True)
    with pytest.raises(ac.BuildError) as err:
        ac.build([folder], tmp_path / "out")
    assert err.value.code == "DUPLICATE_INPUT_FILE"


def test_folder_without_inputs_is_refused(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(ac.BuildError) as err:
        ac.build([tmp_path / "empty"], tmp_path / "out")
    assert err.value.code == "NO_INPUT_FILES"


def test_cli_build_prints_counts_only(tmp_path, capsys):
    folders = _batches(tmp_path)
    code = ac.main(["build", "--in", ",".join(str(f) for f in folders), "--out", str(tmp_path / "out"),
                    "--pm-patients", str(_pm_file(tmp_path, [PM_ROW])), *_ona_args(tmp_path)])
    printed = capsys.readouterr()
    assert code == 0 and (tmp_path / "out" / "Notesfield.csv").exists()
    assert not any(s in printed.out + printed.err for s in ("TESTER", "SAMPLE", "E1001", "E2002", "PMLAST", "PM900001"))


def test_cli_reports_errors_with_code(tmp_path, capsys):
    (tmp_path / "empty").mkdir()
    code = ac.main(["build", "--in", str(tmp_path / "empty"), "--out", str(tmp_path / "out"),
                    "--pm-patients", str(_pm_file(tmp_path, [PM_ROW])), *_ona_args(tmp_path)])
    assert code == 1 and "NO_INPUT_FILES" in capsys.readouterr().err


def test_lookup_query_b_files_are_ignored(tmp_path):
    folder = tmp_path / "a"
    _write(folder, "EHR_S08_surgical_history", [surgery()])
    (folder / "EHR_S05_vitals_B.csv").write_text("HDID,NAME\n1,WEIGHT\n", encoding="utf-8")
    with gzip.open(folder / "EHR_S06_social_history_B.csv.gz", "wt", encoding="utf-8") as fh:
        fh.write("HDID,NAME,DESCRIPTION,OBSTYPE\n1,SMOK STATUS,Smoking,1\n")
    (folder / "manifest.json").write_text("{}", encoding="utf-8")
    ac.build([folder], tmp_path / "out")
    names = {r["name"] for r in _read(tmp_path / "out" / "reconciliation.csv") if r["scope"] == "input"}
    assert names == {"EHR_S08_surgical_history"}


def test_unknown_query_key_fails_loud(tmp_path):
    folder = tmp_path / "a"
    _write(folder, "EHR_S08_surgical_history", [surgery()])
    (folder / "EHR_S09_documents_index.csv.gz").write_bytes(gzip.compress(b"x\n1\n"))
    with pytest.raises(ac.BuildError) as err:
        ac.build([folder], tmp_path / "out")
    assert err.value.code == "UNKNOWN_INPUT_KEY" and "EHR_S09_documents_index" in str(err.value)


def test_header_only_file_with_zero_rows_works(tmp_path):
    folder = tmp_path / "a"
    _write(folder, "EHR_S08_surgical_history", [], gz=True)
    _write(folder, "EHR_S01_problems", [problem()], gz=True)
    ac.build([folder], tmp_path / "out")
    rec = {(r["name"], r["metric"]): r["count"] for r in _read(tmp_path / "out" / "reconciliation.csv")}
    assert rec[("EHR_S08_surgical_history", "rows_in")] == "0" and len(_read(tmp_path / "out" / "Problems.csv")) == 1


def test_parent_folder_of_batch_folders_is_expanded(tmp_path):
    parent = tmp_path / "run"
    _write(parent / "batch_0002", "EHR_S08_surgical_history", [surgery(src_ehr_mrn="E3003")], gz=True)
    _write(parent / "batch_0001", "EHR_S08_surgical_history", [surgery()], gz=True)
    ac.build([parent], tmp_path / "out")
    assert [r["Client Record Number 1"] for r in _read(tmp_path / "out" / "Surgicalhistory.csv")] == ["E1001", "E3003"]


# ---------- 2026-12-03: filed-in-error notes, surgical history observations
@pytest.mark.parametrize("key, row", [("EHR_S05_vitals_A", vital), ("EHR_S02_medications", medication)])
def test_a_row_inside_a_filed_in_error_note_is_excluded_with_its_own_reason(key, row):
    out = run(key, row(include_flag="N", exclude_reason="note filed in error"))
    assert out.kind == ac.EXCLUDED and out.reason == "NOTE_FILED_IN_ERROR"


def test_a_past_surgical_history_observation_becomes_a_surgical_history_note():
    out = run("EHR_S08_surgical_history", surgery(**{"Procedure Code Type": "", "Procedure": "TEST APPENDECTOMY 2001",
                                                     "Note": "surgical procedures, hx of: TEST APPENDECTOMY 2001",
                                                     "src_source": "OBS PAST SURG HX"},
                                                  include_flag="N", exclude_reason="observation - Notesfield SURGICALHISTORY"))
    assert out.kind == ac.NOTE and out.note.section == "SURGICALHISTORY"
    assert "surgical procedures, hx of: TEST APPENDECTOMY 2001" in out.note.text


# ---------- demographics from PM (user 2026-12-04: patient, insurance, appointments come from PM only)
PM_HEADER = ["Patient ID", "Last Name", "First Name", "Middle Name", "Legal Sex", "DOB", "Record Number Category 1",
             "Client Record Number 1", "Record Number Category 2", "Client Record Number 2"]


def _pm_file(tmp_path: Path, rows: list[list[str]]) -> Path:
    path = tmp_path / "demographicsmatch.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(PM_HEADER)
        w.writerows(rows)
    return path


PM_ROW = ["", "PMLAST", "PMFIRST", "Q", "M", "03/04/1981", "Legacy Patient ID", "PM900001", "Legacy EHR ID", "E1001"]


def test_read_pm_patients_keeps_only_the_demographics(tmp_path):
    pm = ac.read_pm_patients(_pm_file(tmp_path, [PM_ROW]))
    assert pm == {"PM900001": {"Last Name": "PMLAST", "First Name": "PMFIRST", "Middle Name": "Q", "DOB": "03/04/1981",
                               "sex": "M"}}


@pytest.mark.parametrize("rows,code", [([PM_ROW, PM_ROW], "PM_PATIENT_DUPLICATE"), ([], "PM_PATIENTS_EMPTY")])
def test_read_pm_patients_refuses_duplicates_and_empty_files(tmp_path, rows, code):
    with pytest.raises(ac.BuildError) as err:
        ac.read_pm_patients(_pm_file(tmp_path, rows))
    assert err.value.code == code and "PM900001" not in str(err.value)


def test_read_pm_patients_refuses_a_file_without_the_pm_id(tmp_path):
    path = tmp_path / "x.csv"
    path.write_text("Last Name,First Name\nA,B\n", encoding="utf-8")
    with pytest.raises(ac.BuildError) as err:
        ac.read_pm_patients(path)
    assert err.value.code == "MISSING_COLUMNS"


def test_clinical_rows_take_name_dob_and_sex_from_pm(tmp_path):
    folder = tmp_path / "a"
    _write(folder, "EHR_S01_problems", [problem(Sex="U")])                    # EHR says U, PM says M
    ac.build([folder], tmp_path / "out", pm_patients=ac.read_pm_patients(_pm_file(tmp_path, [PM_ROW])))
    row = _read(tmp_path / "out" / "Problems.csv")[0]
    assert (row["Last Name"], row["First Name"], row["Middle Name"], row["DOB"], row["Sex"]) == (
        "PMLAST", "PMFIRST", "Q", "03/04/1981", "M")
    assert row["Client Record Number 1"] == "E1001"                           # match key unchanged: Legacy EHR ID


def test_notes_take_the_pm_demographics_too(tmp_path):
    folder = tmp_path / "a"
    _write(folder, "EHR_S07_family_history", [family()])
    ac.build([folder], tmp_path / "out", pm_patients=ac.read_pm_patients(_pm_file(tmp_path, [PM_ROW])))
    note = _read(tmp_path / "out" / "Notesfield.csv")[0]
    assert (note["Last Name"], note["Legal Sex"], note["DOB"]) == ("PMLAST", "M", "03/04/1981")


def test_patient_not_in_the_pm_load_is_excluded(tmp_path):
    folder = tmp_path / "a"
    _write(folder, "EHR_S01_problems", [problem(), problem(**{"Client Record Number 1": "PM900099", "src_ehr_mrn": "E9"})])
    out = tmp_path / "out"
    ac.build([folder], out, pm_patients=ac.read_pm_patients(_pm_file(tmp_path, [PM_ROW])))
    assert [r["Client Record Number 1"] for r in _read(out / "Problems.csv")] == ["E1001"]
    count = {(r["scope"], r["name"], r["metric"], r["reason"]): int(r["count"]) for r in _read(out / "reconciliation.csv")}
    assert count[("input", "EHR_S01_problems", "excluded_by_reason", "NOT_IN_PM_LOAD")] == 1
    affected = {d["id"]: int(d["rows_affected"]) for d in _read(out / "defaults.csv")}
    assert affected["ALL_NOT_IN_PM_LOAD"] == 1 and affected["ALL_PM_DEMOGRAPHICS"] == 1


def test_cli_requires_the_pm_patient_file(tmp_path, capsys):
    with pytest.raises(SystemExit):
        ac.main(["build", "--in", str(tmp_path), "--out", str(tmp_path / "out")])
    assert "--pm-patients" in capsys.readouterr().err


# ---------- T0 cutoff and baseline keys (plan 2026-12-09-stage2-clinical-t0-t1-delta-plan.md)

def _held(out: Path) -> dict[tuple[str, str, str, str], int]:
    return {(r["scope"], r["name"], r["metric"], r["reason"]): int(r["count"]) for r in _read(out / "reconciliation.csv")}


def test_created_cutoff_holds_rows_created_after_it_for_t1(tmp_path):
    folders = _batches(tmp_path)
    _write(folders[0], "EHR_S01_problems", [problem(), problem(src_problem_id="2", src_db_created="12/01/2026 00:01",
                                                               **{"Problem Code": "C2"})], gz=True)
    out = tmp_path / "out"
    ac.build(folders, out, created_cutoff="11/30/2026")
    assert len(_read(out / "Problems.csv")) == 1
    assert _held(out)[("input", "EHR_S01_problems", "excluded_by_reason", "CREATED_AFTER_CUTOFF")] == 1
    assert {d["id"]: int(d["rows_affected"]) for d in _read(out / "defaults.csv")}["T0_CREATED_CUTOFF"] == 1


def test_a_row_created_on_the_cutoff_day_stays_in_t0(tmp_path):
    folders = _batches(tmp_path)
    _write(folders[0], "EHR_S01_problems", [problem(src_db_created="11/30/2026 23:59")], gz=True)
    ac.build(folders, tmp_path / "out", created_cutoff="11/30/2026")
    assert len(_read(tmp_path / "out" / "Problems.csv")) == 1


def test_a_row_without_a_created_date_stays_in_t0_and_is_counted(tmp_path):
    out = tmp_path / "out"
    ac.build(_batches(tmp_path), out, created_cutoff="11/30/2026")
    assert len(_read(out / "Vitals.csv")) == 1                                      # vital() has no created date
    assert {d["id"]: int(d["rows_affected"]) for d in _read(out / "defaults.csv")}["T0_NO_CREATED_DATE"] >= 1


HISTORY_DATED = [("EHR_S06_social_history_A", social, "Note Date"), ("EHR_S07_family_history", family, "Note Date"),
                 ("EHR_S08_surgical_history", surgery, "Surgery Date")]


@pytest.mark.parametrize("key, make, column", HISTORY_DATED)
def test_a_history_row_without_created_date_dated_after_the_cutoff_is_held_for_t1(tmp_path, key, make, column):
    folders = _batches(tmp_path)
    _write(folders[0], key, [make(**{column: "12/05/2026"})])
    out = tmp_path / "out"
    ac.build(folders, out, created_cutoff="11/30/2026")
    assert _held(out)[("input", key, "excluded_by_reason", "DATED_AFTER_CUTOFF")] == 1
    assert {d["id"]: int(d["rows_affected"]) for d in _read(out / "defaults.csv")}["T0_DATED_AFTER_CUTOFF"] == 1


@pytest.mark.parametrize("key, make, column", HISTORY_DATED)
def test_a_history_row_dated_on_the_cutoff_day_stays_in_t0(tmp_path, key, make, column):
    folders = _batches(tmp_path)
    _write(folders[0], key, [make(**{column: "11/30/2026"})])
    out = tmp_path / "out"
    ac.build(folders, out, created_cutoff="11/30/2026")
    assert not any(k[3] == "DATED_AFTER_CUTOFF" for k in _held(out))


def test_the_created_date_wins_over_the_clinical_date(tmp_path):
    folders = _batches(tmp_path)
    _write(folders[0], "EHR_S05_vitals_A", [vital(**{"Date Recorded": "12/05/2026"}, src_db_created="11/01/2026 08:00")])
    out = tmp_path / "out"
    ac.build(folders, out, created_cutoff="11/30/2026")
    assert not any(k[3] in ("DATED_AFTER_CUTOFF", "CREATED_AFTER_CUTOFF") for k in _held(out))


def test_a_vital_without_created_date_recorded_after_the_cutoff_is_held_for_t1(tmp_path):
    folders = _batches(tmp_path)
    _write(folders[0], "EHR_S05_vitals_A", [vital(**{"Date Recorded": "12/05/2026"})])
    out = tmp_path / "out"
    ac.build(folders, out, created_cutoff="11/30/2026")
    assert _held(out)[("input", "EHR_S05_vitals_A", "excluded_by_reason", "DATED_AFTER_CUTOFF")] == 1


def test_a_row_without_any_date_stays_in_t0(tmp_path):
    folders = _batches(tmp_path)
    _write(folders[0], "EHR_S07_family_history", [family(**{"Note Date": ""})])
    out = tmp_path / "out"
    ac.build(folders, out, created_cutoff="11/30/2026")
    assert not any(k[3] == "DATED_AFTER_CUTOFF" for k in _held(out))


def test_without_a_cutoff_nothing_is_held(tmp_path):
    folders = _batches(tmp_path)
    _write(folders[0], "EHR_S01_problems", [problem(src_db_created="12/05/2026 10:00")], gz=True)
    out = tmp_path / "out"
    ac.build(folders, out)
    assert len(_read(out / "Problems.csv")) == 1
    assert not any(k[3] == "CREATED_AFTER_CUTOFF" for k in _held(out))


def test_a_bad_cutoff_is_refused_before_anything_is_written(tmp_path):
    with pytest.raises(ac.BuildError) as err:
        ac.build(_batches(tmp_path), tmp_path / "out", created_cutoff="2026-11-30")
    assert err.value.code == "BAD_CREATED_CUTOFF" and not (tmp_path / "out" / "Problems.csv").exists()


def test_baseline_keys_has_one_line_per_structured_row_and_per_note_item(tmp_path):
    out = tmp_path / "out"
    ac.build(_batches(tmp_path), out)
    keys = _read(out / "baseline_keys.csv")
    assert list(keys[0]) == ["file", "row", "query", "source_id", "ehr_mrn", "fingerprint"]
    for stem in ac.OUTPUT_FILES:
        rows = [k for k in keys if k["file"] == f"{stem}.csv"]
        assert sorted(int(k["row"]) for k in rows) == list(range(1, len(_read(out / f"{stem}.csv")) + 1))
    problems = sorted((k["source_id"], k["ehr_mrn"]) for k in keys if k["file"] == "Problems.csv")
    assert problems == [("1", "E1001"), ("1", "E1001")]                         # problem() and the Hx of row share id 1
    items = sum(int(r["count"]) for r in _read(out / "reconciliation.csv") if r["metric"] == "items_in_notes")
    note_keys = [k for k in keys if k["file"] == "Notesfield.csv"]
    assert len(note_keys) == items and all(k["source_id"] for k in note_keys)
    assert all(re.fullmatch(r"[0-9a-f]{64}", k["fingerprint"]) for k in keys)
    text = (out / "baseline_keys.csv").read_text(encoding="utf-8")
    assert not any(s in text for s in ("TESTER", "SAMPLE", "01/02/1980", "TESTDRUG"))   # ids and hashes only


def test_fingerprint_follows_what_athena_receives_not_source_only_columns(tmp_path):
    def fp(**kw) -> str:
        folder = tmp_path / f"b{len(list(tmp_path.iterdir()))}"
        _write(folder, "EHR_S01_problems", [problem(**kw)])
        out = folder / "out"
        ac.build([folder], out)
        return next(k["fingerprint"] for k in _read(out / "baseline_keys.csv") if k["file"] == "Problems.csv")
    base = fp()
    assert fp(src_db_created="01/01/2020 08:00") == base                        # athena never sees it
    assert fp(Status="INACTIVE", **{"End Date": "01/01/2024"}) != base           # athena sees it
    assert fp(**{"Extraction Date": "12/17/2026"}) == base                      # the pull date: every pull differs, the item not


# ---------- whose problems and medications (C1 / C2, confirmed 12/14 - 12/16)
ONA_LOC, OTHER_LOC = "Oregon Neurology Associates", "Test Urology"


def _ona_args(tmp_path: Path) -> list[str]:
    billed, users = tmp_path / "billed.csv", tmp_path / "users.csv"
    billed.write_text("Record Number Category,Client Record Number,Diagnosis Codes\nLegacy Patient ID,PM900001,G43.909;Z99\n",
                      encoding="utf-8")
    users.write_text('signed_by\n"TESTDOC, ONA"\n', encoding="utf-8")
    return ["--billed-dx", str(billed), "--ona-users", str(users)]


def _ona_build(tmp_path: Path, key: str, rows: list[dict]) -> tuple[Path, dict[str, int]]:
    _write(tmp_path / "a", key, rows)
    out = tmp_path / "out"
    ac.build([tmp_path / "a"], out, ona=OnaScope(frozenset({"TESTDOC, ONA"}), {"PM900001": frozenset({"G43"})}))
    return out, {d["id"]: int(d["rows_affected"]) for d in _read(out / "defaults.csv")}


def test_only_ona_entered_or_ona_billed_problems_migrate(tmp_path):
    other = {"src_entered_location": OTHER_LOC, "src_signed_by": "ELSE, SOMEONE"}
    out, affected = _ona_build(tmp_path, "EHR_S01_problems", [
        problem(src_problem_id="1", src_entered_location=ONA_LOC), problem(**{**other, "src_problem_id": "2"}),
        problem(**{**other, "src_problem_id": "3", "ICD-10 Codes": "G43.1"}),
        problem(**{**other, "src_problem_id": "4", "Problem Code": "", "Problem Code Type": "", "ICD-10 Codes": ""})])
    assert [k["source_id"] for k in _read(out / "baseline_keys.csv")] == ["1", "3"]
    assert _held(out)[("input", "EHR_S01_problems", "excluded_by_reason", "PROBLEM_OTHER_PRACTICE")] == 2
    assert (affected["PRB_ONA_ENTERED"], affected["PRB_ONA_BILLED"], affected["PRB_OTHER_PRACTICE_EXCLUDED"]) == (1, 1, 2)


def test_other_practices_medications_migrate_only_while_active(tmp_path):
    other = {"src_entered_location": OTHER_LOC, "src_signed_by": "ELSE, SOMEONE"}
    out, affected = _ona_build(tmp_path, "EHR_S02_medications", [
        medication(**{**other, "src_medication_id": "1"}), medication(**{**other, "src_medication_id": "2", "Status": "0"}),
        medication(src_medication_id="3", Status="0", src_entered_location=ONA_LOC),
        medication(src_medication_id="4", Status="0", src_entered_location=OTHER_LOC, src_signed_by="TESTDOC, ONA"),
        medication(**{**other, "src_medication_id": "5", "Status": "0", "Medication ID": "", "include_flag": "N",
                      "exclude_reason": "uncoded - Notesfield MEDICATIONLIST"})])
    assert sorted(k["source_id"] for k in _read(out / "baseline_keys.csv")) == ["1", "3", "4"]
    assert _held(out)[("input", "EHR_S02_medications", "excluded_by_reason", "MEDICATION_OTHER_PRACTICE_INACTIVE")] == 2
    assert (affected["MED_ONA_ENTERED"], affected["MED_OTHER_PRACTICE_ACTIVE"]) == (2, 1)


def test_allergies_and_immunizations_of_every_practice_still_migrate(tmp_path):
    _write(tmp_path / "a", "EHR_S03_allergies", [allergy()])
    out, _ = _ona_build(tmp_path, "EHR_S04_immunizations", [immunization()])
    assert len(_read(out / "Allergies.csv")) == 1 and len(_read(out / "Immunization.csv")) == 1


@pytest.mark.parametrize("missing", ["--billed-dx", "--ona-users"])
def test_cli_requires_the_ona_rule_inputs(tmp_path, capsys, missing):               # never an unfiltered build by accident
    args = _ona_args(tmp_path)
    i = args.index(missing)
    with pytest.raises(SystemExit):
        ac.main(["build", "--in", str(tmp_path), "--out", str(tmp_path / "out"), "--pm-patients", "x", *args[:i], *args[i + 2:]])
    assert missing in capsys.readouterr().err


# ---------- social history: only the latest value per item (Natalie 12/17)
def _soc(item: str, date: str, text: str) -> ac.NoteItem:
    return ac.NoteItem("SOCIALHISTORY", date, "", "Social history", text, item)


def test_social_history_keeps_only_the_latest_value_per_item():
    items = [_soc("SMOK STATUS", "03/01/2023", "Smoking status: never"),
             _soc("SMOK STATUS", "09/01/2025", "Smoking status: former"),
             _soc("SMOK STATUS", "03/01/2024", "Smoking status: never"),
             _soc("ALCOHOL USE", "01/01/2020", "Alcohol use: none")]
    sources = [("q", "1"), ("q", "2"), ("q", "3"), ("q", "4")]
    kept, kept_sources, dropped = ac.latest_per_item("SOCIALHISTORY", items, sources)
    assert sorted((i.item, i.text) for i in kept) == [("ALCOHOL USE", "Alcohol use: none"),
                                                       ("SMOK STATUS", "Smoking status: former")]
    assert sorted(s for _, s in kept_sources) == ["2", "4"] and dropped == 2


def test_latest_per_item_same_date_takes_the_later_entry_and_dated_beats_undated():
    items = [_soc("SMOK STATUS", "09/01/2025", "Smoking status: never"),
             _soc("SMOK STATUS", "09/01/2025", "Smoking status: former"),
             _soc("VAPE_USE", "", "Vape use: yes"), _soc("VAPE_USE", "01/01/2019", "Vape use: no")]
    kept, _, dropped = ac.latest_per_item("SOCIALHISTORY", items, [("q", "10"), ("q", "9"), ("q", "1"), ("q", "2")])
    assert sorted(i.text for i in kept) == ["Smoking status: never", "Vape use: no"] and dropped == 2


def test_latest_per_item_leaves_other_sections_untouched():
    fam = [ac.NoteItem("FAMILYHISTORY", "01/01/2020", "", "Family history", "Mother: x", "A"),
           ac.NoteItem("FAMILYHISTORY", "01/01/2021", "", "Family history", "Mother: y", "A")]
    kept, _, dropped = ac.latest_per_item("FAMILYHISTORY", fam, [("q", "1"), ("q", "2")])
    assert kept == fam and dropped == 0


def test_build_social_note_has_one_line_per_item_and_counts_the_dropped(tmp_path):
    out = tmp_path / "out"
    ac.build(_batches(tmp_path), out)
    notes = {(n["Client Record Number 1"], n["Section Name"]): n for n in _read(out / "Notesfield.csv")}
    note = notes[("E2002", "SOCIALHISTORY")]
    assert note["Notes"] == "01/01/2022 Social history: Smoking status: former"
    rec = {(r["scope"], r["name"], r["metric"], r["reason"]): int(r["count"]) for r in _read(out / "reconciliation.csv")}
    assert rec[("output", "Notesfield.csv", "items_not_latest_dropped", "SOCIALHISTORY")] == 1
    affected = {d["id"]: int(d["rows_affected"]) for d in _read(out / "defaults.csv")}
    assert affected["SOC_LATEST_ONLY"] == 1
    keys = [k for k in _read(out / "baseline_keys.csv") if k["query"] == "EHR_S06_social_history_A"]
    assert len(keys) == 1                                       # the dropped value is not sent, so it has no key
