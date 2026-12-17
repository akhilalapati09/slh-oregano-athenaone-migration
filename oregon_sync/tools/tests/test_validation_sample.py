"""Unit tests for oregon_sync/tools/validation_sample.py: tag each patient with the scenarios their rows exercise, pick a
small sample that covers every scenario, write a counts-only scenario report and a filtered copy of the raw batch files.
Synthetic patients only.   py -m pytest oregon_sync/tools/tests/test_validation_sample.py -q"""
from __future__ import annotations

import csv
import gzip

import pytest

from oregon_sync.tools import athena_clinical as ac
from oregon_sync.tools import validation_sample as vs

PAT = {"Last Name": "Doe", "First Name": "Jo", "DOB": "01/02/1970"}


def _write(folder, key, header, rows, gz=True):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (f"{key}.csv.gz" if gz else f"{key}.csv")
    opener = gzip.open if gz else open
    with opener(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=header)
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in header})
    return path


def _scope(mrn, **kw):
    return {"src_ehr_mrn": mrn, **PAT, "Legal Sex": "F", "Client Record Number 1": f"PM{mrn}", "src_ehr_status": "A",
            "src_live_charts_for_pm_id": "1", "restricted_chart": "N", "home_location_expected": "Y", "other_id_spaces": "",
            "chart_merges": "0", "src_nkda": "", **kw}


S00_HEADER = ["src_ehr_mrn", "Last Name", "First Name", "DOB", "Legal Sex", "Client Record Number 1", "src_ehr_status",
              "src_live_charts_for_pm_id", "restricted_chart", "home_location_expected", "other_id_spaces", "chart_merges",
              "src_nkda"]
S01_HEADER = list(ac.QUERIES["EHR_S01_problems"].required)
S06_HEADER = list(ac.QUERIES["EHR_S06_social_history_A"].required)


def _problem(mrn, code_type="SNOMED", code="123", qualifier="", flag="Y", note="Migraine"):
    return {"src_ehr_mrn": mrn, **PAT, "Sex": "F", "Problem Code Type": code_type, "Problem Code": code,
            "Start Date": "01/01/2020", "Status": "ACTIVE", "Problem Note": note, "Extraction Date": "12/02/2026",
            "src_qualifier": qualifier, "include_flag": flag}


@pytest.fixture
def raw(tmp_path):
    root = tmp_path / "raw"
    _write(root / "b0001", "EHR_S00_patient_scope", S00_HEADER,
           [_scope("1"), _scope("2", src_ehr_status="X", restricted_chart="Y"), _scope("3", src_live_charts_for_pm_id="2"),
            _scope("4")])
    _write(root / "b0001", "EHR_S01_problems", S01_HEADER,
           [_problem("1"), _problem("2", code_type="ICD-10", code="G43.909"), _problem("2", qualifier="R/O"),
            _problem("3", code_type="", code="", flag="N", note='He said "ok", then left')])
    _write(root / "b0002", "EHR_S00_patient_scope", S00_HEADER, [_scope("5", src_nkda="Y")])
    _write(root / "b0002", "EHR_S06_social_history_A", S06_HEADER,
           [{"src_ehr_mrn": "5", **PAT, "Legal Sex": "F", "src_obs_name": "SMOK STATUS", "Notes": "Smoking: never " + "x" * 50, "Note Date": f"0{d}/01/2020"}
            for d in range(1, 10)])
    return root


def test_scan_tags_row_rules_and_patient_traits(raw):
    tags, _ = vs.scan([raw])
    assert "PRB_CODE_SNOMED" in tags["1"] and "PRB_CODE_ICD10" in tags["2"]
    assert "PRB_RULED_OUT_EXCLUDED" in tags["2"]
    assert {"PT_DECEASED", "PT_RESTRICTED_CHART"} <= tags["2"] and "PT_SEVERAL_CHARTS" in tags["3"]
    assert "TXT_QUOTE_OR_COMMA" in tags["3"] and "ALG_NKDA_NOTE" in tags["5"]
    assert "PT_NO_CLINICAL_DATA" in tags["4"] and "PT_NO_CLINICAL_DATA" not in tags["1"]


def test_long_note_section_is_tagged_as_truncation_candidate(raw, monkeypatch):
    monkeypatch.setattr(vs, "NOTE_MAX", 200)
    tags, _ = vs.scan([raw])
    assert "NOTE_TRUNCATED" in tags["5"]


def test_selection_covers_every_scenario_deterministically_within_the_cap():
    tags = {"a": {"X", "Y"}, "b": {"Y"}, "c": {"Z"}, "d": {"X"}, "e": set(), "f": set()}
    first = vs.select(tags, per_scenario=1, target=4, cap=5)
    assert first == vs.select(tags, per_scenario=1, target=4, cap=5)
    assert {"X", "Y", "Z"} <= set().union(*(tags[m] for m in first)) and len(first) == 4
    assert len(vs.select(tags, per_scenario=2, target=1, cap=3)) == 3            # cap wins over coverage


def test_eligible_list_limits_the_pool(raw):
    tags, _ = vs.scan([raw])
    picked = vs.select({m: t for m, t in tags.items() if m in {"1", "2"}}, per_scenario=1, target=10, cap=10)
    assert set(picked) <= {"1", "2"}


def test_scenario_report_counts_population_and_sample_and_flags_gaps(raw):
    tags, _ = vs.scan([raw])
    rows = vs.scenario_rows(tags, ["1"])
    by_id = {r["scenario"]: r for r in rows}
    assert by_id["PRB_CODE_SNOMED"]["patients_in_sample"] == 1
    assert by_id["PT_DECEASED"]["covered"] == "NO" and by_id["PT_DECEASED"]["patients_in_data"] == 1
    assert by_id["PT_DECEASED"]["description"]
    absent = by_id["PT_OTHER_PRACTICE_ID"]
    assert absent["patients_in_data"] == 0 and absent["covered"] == "NOT IN DATA"
    assert all(set(r) == set(vs.REPORT_COLUMNS) for r in rows)


def test_subset_copies_only_the_sample_rows_and_the_builder_accepts_it(raw, tmp_path):
    out = tmp_path / "subset"
    kept = vs.subset([raw], {"2", "5"}, out)
    assert kept["EHR_S01_problems"] == 2 and kept["EHR_S00_patient_scope"] == 2
    built = ac.build([out], tmp_path / "athena", extraction_date="12/02/2026")
    with open(tmp_path / "athena" / "Problems.csv", encoding="utf-8") as fh:
        mrns = {r["Client Record Number 1"] for r in csv.DictReader(fh)}
    assert mrns == {"2"} and built["rows_in"] == 2 + 2 + 9


def test_main_writes_reports_and_never_prints_patient_values(raw, tmp_path, capsys):
    out = tmp_path / "sample"
    assert vs.main(["--in", str(raw), "--out", str(out), "--target", "3", "--cap", "4"]) == 0
    printed = capsys.readouterr().out
    assert "Doe" not in printed and "PM1" not in printed and "scenarios" in printed
    assert (out / "scenarios.csv").is_file() and (out / "sample_patients.csv").is_file() and (out / "raw").is_dir()
    with open(out / "scenarios.csv", encoding="utf-8") as fh:
        text = fh.read()
    assert "Doe" not in text and "PM1" not in text                              # the scenario report is counts only


def test_rules_that_apply_to_every_row_are_reported_as_all_rows(raw):
    tags, _ = vs.scan([raw])
    by_id = {r["scenario"]: r for r in vs.scenario_rows(tags, ["1"])}
    for rule in ("ALL_MATCH_KEY", "ALL_FULL_HISTORY", "NOTE_ONE_PER_SECTION"):
        assert by_id[rule]["covered"] == "ALL ROWS"
    assert by_id["ALL_NO_EHR_ID"]["covered"] == "NOT IN DATA"


def test_note_date_rules_are_tagged_per_patient(tmp_path):
    root = tmp_path / "raw"
    _write(root / "b0001", "EHR_S00_patient_scope", S00_HEADER, [_scope("7")])
    _write(root / "b0001", "EHR_S06_social_history_A", S06_HEADER,
           [{"src_ehr_mrn": "7", **PAT, "Legal Sex": "F", "src_obs_name": "SMOK STATUS", "Notes": "Smoking: never", "Note Date": ""}])
    tags, _ = vs.scan([root])
    assert "NOTE_DATE_UNKNOWN" in tags["7"]


# ---------- data quality / integrity scenarios
S05_HEADER = list(ac.QUERIES["EHR_S05_vitals_A"].required)
S02_HEADER = list(ac.QUERIES["EHR_S02_medications"].required)


def _vital(mrn, name, value, unit, date="03/01/2020", time="10:00"):
    return {"src_ehr_mrn": mrn, **PAT, "Legal Sex": "F", "Vital Name": name, "Value": value, "Units": unit,
            "Date Recorded": date, "Time Recorded": time, "include_flag": "Y"}


def _med(mrn, **kw):
    base = {"src_ehr_mrn": mrn, **PAT, "Legal Sex": "F", "Medication Name": "Drug", "Medication ID": "12345678901",
            "Concept Type": "NDC", "Start Date": "01/01/2020", "Status": "1", "Extraction Date": "12/02/2026",
            "include_flag": "Y"}
    return {**base, **kw}


@pytest.fixture
def dq(tmp_path):
    root = tmp_path / "raw"
    _write(root / "b0001", "EHR_S00_patient_scope", S00_HEADER,
           [_scope("10"), _scope("11", src_ehr_status="X"), _scope("12"), _scope("13", **{"Last Name": "Other"})])
    _write(root / "b0001", "EHR_S01_problems", S01_HEADER, [
        {**_problem("10", code_type="ICD-10", code="BAD"), "Start Date": "01/01/2030"},          # future + ICD format
        {**_problem("10", code="12"), "Start Date": "01/01/1850"},                                 # very old + SNOMED format
        {**_problem("12"), "Start Date": "01/01/1960"},                                            # before birth (1970)
        {**_problem("12"), "Start Date": "05/01/2020", "End Date": "01/01/2020"},                  # end before start
        {**_problem("11")},                                                                          # deceased + active
        {**_problem("12", note="tab\there")},                                                       # hidden character
    ])
    _write(root / "b0001", "EHR_S02_medications", S02_HEADER, [
        _med("10", **{"Medication ID": "123"}),                                                     # NDC format
        _med("12", **{"Stop Date": "06/01/2020"}),                                                  # active with stop date
        _med("12", **{"Medication Name": "X" * 300}),                                               # over-long name
        _med("10"), _med("10"),                                                                      # duplicate rows
    ])
    _write(root / "b0001", "EHR_S05_vitals_A", S05_HEADER, [
        _vital("10", "Weight", "1500", "lb"), _vital("10", "Blood Pressure", "80/120", ""),
        _vital("12", "Pulse Rate", "70", "", time="09:00"), _vital("12", "Pulse Rate", "72", "", time="11:00"),
        _vital("12", "Blood Pressure", "120-80", ""),
    ])
    stage1 = tmp_path / "demographicsmatch.csv"
    with stage1.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Last Name", "First Name", "Legal Sex", "DOB", "Record Number Category 2", "Client Record Number 2"])
        w.writerow(["Doe", "Jo", "F", "01/02/1970", "Legacy EHR ID", "10"])
        w.writerow(["Doe", "Jo", "M", "01/03/1970", "Legacy EHR ID", "11"])                     # sex + DOB differ
        w.writerow(["Doe", "Jo", "F", "01/02/1970", "Legacy EHR ID", "13"])                     # name differs
    return root, stage1


def test_quality_checks_tag_the_right_patients(dq):
    root, stage1 = dq
    tags, _ = vs.scan([root], as_of="12/02/2026", stage1=vs.load_stage1(stage1))
    assert {"DQ_FUTURE_DATE", "DQ_ICD10_FORMAT", "DQ_VERY_OLD_DATE", "DQ_SNOMED_FORMAT", "DQ_NDC_FORMAT",
            "DQ_DUPLICATE_ROW", "DQ_VITAL_IMPLAUSIBLE", "DQ_BP_INVALID"} <= tags["10"]
    assert {"DQ_DATE_BEFORE_BIRTH", "DQ_END_BEFORE_START", "DQ_STATUS_CONFLICT", "DQ_HIDDEN_CHARACTERS",
            "DQ_FIELD_TOO_LONG", "DQ_VITALS_SAME_DAY", "DQ_BP_INVALID", "DQ_NOT_IN_STAGE1"} <= tags["12"]
    assert {"DQ_DECEASED_WITH_ACTIVE_DATA", "DQ_SEX_MISMATCH_STAGE1", "DQ_DOB_MISMATCH_STAGE1"} <= tags["11"]
    assert "DQ_NAME_MISMATCH_STAGE1" in tags["13"]
    clean = {t for t in tags["10"] if t.startswith("DQ_")}
    assert not clean & {"DQ_NOT_IN_STAGE1", "DQ_NAME_MISMATCH_STAGE1", "DQ_DATE_BEFORE_BIRTH", "DQ_VITALS_SAME_DAY"}


def test_all_twenty_quality_scenarios_are_reported_and_stage1_checks_say_not_checked_without_the_file(dq):
    root, _ = dq
    dq_ids = [t for t in vs.TRAITS if t.startswith("DQ_")]
    assert len(dq_ids) == 27
    tags, _ = vs.scan([root], as_of="12/02/2026")
    by_id = {r["scenario"]: r for r in vs.scenario_rows(tags, [], unchecked=vs.STAGE1_CHECKS)}
    assert by_id["DQ_NOT_IN_STAGE1"]["covered"] == "NOT CHECKED" and by_id["DQ_FUTURE_DATE"]["covered"] == "NO"


def test_valid_codes_and_vitals_raise_no_quality_flag():
    row = {"Problem Code Type": "ICD-10", "Problem Code": "G43.909", "ICD-10 Codes": "G43.909; R51.9"}
    assert not vs.code_flags("EHR_S01_problems", row)
    assert not vs.code_flags("EHR_S01_problems", {"Problem Code Type": "SNOMED", "Problem Code": "37796009"})
    assert vs.vital_flags({"Vital Name": "Blood Pressure", "Value": "120/80", "Units": ""}) == set()
    assert vs.vital_flags({"Vital Name": "Temperature", "Value": "98.6", "Units": "deg F"}) == set()
    assert vs.vital_flags({"Vital Name": "Temperature", "Value": "37", "Units": "C"}) == set()


def test_checklist_gives_expected_counts_per_patient_for_side_by_side_review(raw):
    rows = {r["ehr_mrn"]: r for r in vs.checklist([raw], {"2": "PM2", "5": "PM5"})}
    assert set(rows) == {"2", "5"}
    two = rows["2"]
    assert (two["pm_id"], two["Problems"], two["note_PROBLEMLIST"], two["excluded"]) == ("PM2", 1, 0, 1)   # R/O row: not migrated (client 12/02)
    assert rows["5"]["note_SOCIALHISTORY"] == 9 and rows["5"]["Problems"] == 0
    assert two["athena_matches_old_ehr"] == "" and "reviewer_comments" in two     # left for the reviewer


S03_HEADER = list(ac.QUERIES["EHR_S03_allergies"].required)


def test_completeness_checks_old_data_must_appear_in_new(tmp_path):
    root = tmp_path / "raw"
    _write(root / "b0001", "EHR_S00_patient_scope", S00_HEADER,
           [_scope("20"), _scope("21", **{"Legal Sex": ""}), _scope("22")])
    _write(root / "b0001", "EHR_S01_problems", S01_HEADER, [
        {**_problem("20"), "DOB": "01/01/1999"},                                                   # identity differs
        _problem("22"), {**_problem("22"), "Start Date": "02/02/2021"},                             # same code twice
        _problem("23"),                                                                              # no scope row
    ])
    _write(root / "b0001", "EHR_S02_medications", S02_HEADER,
           [_med("21"), _med("21", Status="0", **{"Start Date": "02/01/2020"})])                     # active + inactive
    _write(root / "b0001", "EHR_S03_allergies", S03_HEADER, [
        {"src_ehr_mrn": "20", **PAT, "Legal Sex": "F", "Allergy Code": "11111111111", "Allergy Concept Type": "NDC",
         "Allergy Status": "1", "Onset Date": d, "include_flag": "Y"} for d in ("01/01/2019", "01/01/2020")])
    stage1 = tmp_path / "demo.csv"
    with stage1.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Last Name", "First Name", "Legal Sex", "DOB", "Record Number Category 1", "Client Record Number 1",
                    "Record Number Category 2", "Client Record Number 2"])
        w.writerow(["Doe", "Jo", "F", "01/02/1970", "Legacy Patient ID", "PM20", "Legacy EHR ID", "20"])
        w.writerow(["Doe", "Jo", "F", "01/02/1970", "Legacy Patient ID", "OTHER", "Legacy EHR ID", "22"])  # PM id differs
        w.writerow(["Doe", "Jo", "F", "01/02/1970", "Legacy Patient ID", "PM99", "Legacy EHR ID", "99"])   # not extracted
    tags, _ = vs.scan([root], as_of="12/02/2026", stage1=vs.load_stage1(stage1))
    assert {"DQ_IDENTITY_DIFFERS_ACROSS_FILES", "DQ_ATHENA_DUPLICATE_KEY"} <= tags["20"]
    assert {"DQ_SEX_UNKNOWN", "DQ_ACTIVE_AND_INACTIVE_SAME_CODE"} <= tags["21"]
    assert {"DQ_PM_ID_MISMATCH_STAGE1", "DQ_ATHENA_DUPLICATE_KEY"} <= tags["22"]
    assert "DQ_ROWS_WITHOUT_SCOPE" in tags["23"] and "DQ_STAGE1_PATIENT_NOT_EXTRACTED" in tags["99"]
    assert "DQ_PM_ID_MISMATCH_STAGE1" not in tags["20"] and "DQ_ROWS_WITHOUT_SCOPE" not in tags["20"]


def test_main_without_stage1_warns_that_the_athena_files_keep_ehr_demographics(raw, tmp_path, capsys):
    assert vs.main(["--in", str(raw), "--out", str(tmp_path / "s"), "--target", "3", "--cap", "4"]) == 0
    assert "WARNING: no --stage1" in capsys.readouterr().out
