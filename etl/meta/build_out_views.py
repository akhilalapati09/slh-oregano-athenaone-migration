"""Generates etl/sql/50_out_views.sql: the OUTPUT layer, athena header names in the exact order of column_map.csv,
selected from the xform tables. No logic - columns with no source are NULL. Fails if a referenced xform column does
not exist in the xform SQL (catches typos before anything runs).   python etl/meta/build_out_views.py"""
import csv
import re
from pathlib import Path

ETL = Path(__file__).resolve().parent.parent
VIEWS = {  # athena file -> (view, xform table, xform sql, {athena column: xform column})
    "Demographicsmatch": ("out.demographicsmatch", "xform.patient", ("30_xform_patient.sql", "36_xform_crn.sql"), {
        "Last Name": "last_name", "First Name": "first_name", "Middle Name": "middle_name", "Name Suffix": "name_suffix",
        "Previous Last Name": "previous_last_name", "Previous First Name": "previous_first_name", "Legal Sex": "legal_sex",
        "DOB": "dob", "SSN": "ssn", "Address": "address", "Address Line 2": "address_line_2", "City": "city",
        "State or Province": "state", "Zip Code": "zip", "Country": "country", "Home Phone": "home_phone",
        "Work Phone": "work_phone", "Mobile Phone": "mobile_phone", "Contact Preference": "contact_preference",
        "Sexual Orientation": "sexual_orientation", "Gender Identity": "gender_identity", "First Name Used": "first_name_used",
        "Preferred Pronouns": "preferred_pronouns", "Primary Department": "primary_department",
        "Registration Date": "registration_date", "Usual Provider": "usual_provider", "Race": "race", "Race2": "race2",
        "Race3": "race3", "Ethnicity 1": "ethnicity_1", "Primary Language": "primary_language",
        "Marital Status": "marital_status", "Referral Source": "referral_source", "Patient Status": "patient_status",
        "Employer name": "employer_name", "Employer phone": "employer_phone", "Employer Address": "employer_address",
        "Employer City": "employer_city", "Employer State": "employer_state", "Employer ZIP": "employer_zip",
        "Patient Relationship to Guarantor": "patient_relationship_to_guarantor",
        "Guarantor Last Name": "guarantor_last_name", "Guarantor First Name": "guarantor_first_name",
        "Guarantor Middle Init./Name": "guarantor_middle_name", "Guarantor Name Suffix": "guarantor_name_suffix",
        "Guarantor DOB": "guarantor_dob", "Guarantor SSN": "guarantor_ssn", "Guarantor Address": "guarantor_address",
        "Guarantor Address Line 2": "guarantor_address_line_2", "Guarantor City": "guarantor_city",
        "Guarantor State": "guarantor_state", "Guarantor ZIP": "guarantor_zip", "Guarantor Phone": "guarantor_phone",
        "Guarantor Employer Name": "guarantor_employer_name", "Guardian Last Name": "guardian_last_name",
        "Guardian First Name": "guardian_first_name", "Guardian Middle Init./Name": "guardian_middle_name",
        "Guardian Name Suffix": "guardian_name_suffix", "Emergency Contact Name": "emergency_contact_name",
        "Emergency Contact Relationship": "emergency_contact_relationship",
        "Emergency Contact Phone": "emergency_contact_phone", "Emergency Contact Mobile Phone": "emergency_contact_mobile_phone",
        "Email": "email", "Notes": "notes", "Deceased Date": "deceased_date",
        "Notice of Privacy Given": "notice_of_privacy_given", "Date Notice of Privacy Given": "date_notice_of_privacy_given",
        "Release of Billing Information": "release_of_billing_information",
        "Effective Date of Release of Billing Information": "effective_date_release_of_billing",
        "Assignment of Benefits": "assignment_of_benefits",
        "Effective Date of Assignment of Benefits": "effective_date_assignment_of_benefits",
        "Record Number Category 1": "record_number_category", "Client Record Number 1": "client_record_number",
        "Record Number Category 2": "ehr_record_category", "Client Record Number 2": "ehr_record_number"}),  # set in 36
    "Patientinsurance": ("out.patientinsurance", "xform.policy", "31_xform_policy.sql", {
        "Last Name": "last_name", "First Name": "first_name", "Middle Name": "middle_name", "Legal Sex": "legal_sex",
        "DOB": "dob", "SSN": "ssn", "Home Phone": "home_phone", "Work Phone": "work_phone", "Mobile Phone": "mobile_phone",
        "Address": "address", "Address Line 2": "address_line_2", "City": "city", "State": "state", "ZIP Code": "zip",
        "Record Number Category 1": "record_number_category", "Client Record Number 1": "client_record_number",
        "Insurance Type": "insurance_type", "athena Insurance Package ID": "athena_insurance_package_id",
        "Insurance Company ID": "insurance_company_id", "Insurance Company Address 1": "insurance_company_address_1",
        "Insurance Company Address 2": "insurance_company_address_2", "Insurance Company City": "insurance_company_city",
        "Insurance Company State": "insurance_company_state", "Insurance Company Zip": "insurance_company_zip",
        "Insurance Plan Name": "insurance_plan_name", "Insurance Plan ID": "insurance_plan_id",
        "Insurance Member ID": "insurance_member_id", "Policy / Group Number": "policy_group_number",
        "Policy Issue Date": "policy_issue_date", "Policy Expiration Date": "policy_expiration_date",
        "Policy Notes": "policy_notes", "Patient's Relationship to Policy Holder": "relationship_to_policy_holder",
        "Policy Holder Last Name": "policy_holder_last_name", "Policy Holder First Name": "policy_holder_first_name",
        "Policy Holder Middle Initial": "policy_holder_middle_initial", "Policy Holder Suffix": "policy_holder_suffix",
        "Policy Holder Sex": "policy_holder_sex", "Policy Holder DOB": "policy_holder_dob",
        "Policy Holder SSN": "policy_holder_ssn", "Policy Holder Address": "policy_holder_address",
        "Policy Holder Address Line 2": "policy_holder_address_line_2", "Policy Holder City": "policy_holder_city",
        "Policy Holder State": "policy_holder_state", "Policy Holder Zip": "policy_holder_zip", "Cancel Y/N": "cancel_yn"}),
    "Appointment": ("out.appointment", "xform.appointment", "32_xform_appointment.sql", {
        "Last Name": "last_name", "First Name": "first_name", "Middle Name": "middle_name", "Legal Sex": "legal_sex",
        "DOB": "dob", "SSN": "ssn", "Address": "address", "Address Line 2": "address_line_2", "City": "city",
        "State or Province": "state", "Zip Code": "zip", "Country": "country", "Home Phone": "home_phone",
        "Work Phone": "work_phone", "Mobile Phone": "mobile_phone", "Department": "department",
        "Provider Name": "provider_name", "Appointment Type": "appointment_type", "Appointment Date": "appointment_date",
        "Start Time": "start_time", "Duration": "duration", "Notes": "notes",
        "Record Number Category": "record_number_category", "Client Record Number": "client_record_number",
        "Show Notes on Schedule": "show_notes_on_schedule"}),
    "EncounterHistory": ("out.encounter_history", "xform.encounter", "33_xform_encounter.sql", {
        "Record Number Category": "record_number_category", "Client Record Number": "client_record_number",
        "Last Name": "last_name", "First Name": "first_name", "DOB": "dob", "Legal Sex": "legal_sex",
        "Encounter ID": "encounter_id", "Ticket Number": "ticket_number", "Encounter Date": "encounter_date",
        "Department": "department", "Rendering Provider": "rendering_provider", "Referring Provider": "referring_provider",
        "Referring Provider NPI": "referring_provider_npi", "Billing Company": "billing_company",
        "Financial Class": "financial_class", "Primary Insurance": "primary_insurance", "Diagnosis Codes": "diagnosis_codes",
        "Diagnosis Descriptions": "diagnosis_descriptions", "Procedure Codes": "procedure_codes",
        "Procedure Descriptions": "procedure_descriptions", "Total Charges": "total_charges",
        "Encounter Description": "encounter_description"}),
    "ProviderWorksheet": ("out.provider_worksheet", "xform.provider", "34_xform_provider.sql", {
        "PM Provider ID": "pm_provider_id", "PM Provider Type": "provider_type", "Active": "active",
        "PM Name (crosswalk key)": "pm_name", "Last Name": "last_name", "First Name": "first_name",
        "Middle Name": "middle_name", "Suffix": "suffix", "NPI": "npi", "Specialty": "specialty",
        "Patients (usual provider)": "patients_usual_provider", "Appointments (all)": "appointments_all",
        "Future Appointments": "appointments_future", "Encounters": "encounters", "Last Seen": "last_seen",
        "athena Provider": "athena_provider"}),
    "Clientrecordnumber": ("out.clientrecordnumber", "xform.client_record_number", "36_xform_crn.sql", {
        "Last Name": "last_name", "First Name": "first_name", "Middle Name": "middle_name", "Legal Sex": "legal_sex",
        "DOB": "dob", "SSN": "ssn", "Address": "address", "Address Line 2": "address_line_2", "City": "city",
        "State": "state", "ZIP Code": "zip", "Home Phone": "home_phone", "Work Phone": "work_phone",
        "Mobile Phone": "mobile_phone", "Record Number Category": "record_number_category",
        "Client Record Number": "record_number"}),
}
SPLITS = {  # extra views over the same athena file, split by a condition (same columns, same order)
    "out.appointment": [("out.appointment_future", "is_future = 1"), ("out.appointment_history", "is_future = 0")],
}
ORDER_BY = {"out.demographicsmatch": "patient_profile_id", "out.patientinsurance":
            "patient_profile_id, CASE insurance_type WHEN 'Primary' THEN 1 WHEN 'Secondary' THEN 2 ELSE 3 END",
            "out.appointment": "appt_start_src, appointments_id", "out.encounter_history": "encounter_date_src, patient_visit_id",
            "out.provider_worksheet": "appointments_future DESC, encounters DESC, pm_name",
            "out.clientrecordnumber": "patient_profile_id, record_seq"}


def xform_columns(sql_files: str | tuple[str, ...]) -> set[str]:
    cols = set()
    for sql_file in (sql_files,) if isinstance(sql_files, str) else sql_files:
        text = (ETL / "sql" / sql_file).read_text(encoding="utf-8")
        cols |= set(re.findall(r"\bAS\s+([a-z_0-9]+)\b", text))
        cols |= set(re.findall(r"\bpt\.([a-z_0-9]+)\b", text))      # patient columns reused from xform.patient
        for added in re.findall(r"ALTER TABLE \S+ ADD ([^;]+)", text):  # columns a later step adds to the table
            cols |= set(re.findall(r"\b([a-z_0-9]+)\s+varchar\(", added))
    return cols


rows = list(csv.DictReader((ETL / "meta" / "column_map.csv").open(encoding="utf-8-sig")))
parts, problems = ["/* 50_out - OUTPUT layer (GENERATED by etl/meta/build_out_views.py from column_map.csv - do not edit).\n"
                   "   athena header names in the exact template order; included records only; no logic. */"], []
for athena_file, (view, table, sql_file, cmap) in VIEWS.items():
    have = xform_columns(sql_file)
    cols = sorted((r for r in rows if r["athena_file"] == athena_file), key=lambda r: int(r["order"]))
    if not cols:
        problems.append(f"{athena_file} has no columns in column_map.csv (run build_column_map.py first)")
    lines = []
    for r in cols:
        src = cmap.get(r["athena_column"])
        if src and src not in have:
            problems.append(f"{athena_file}.{r['athena_column']} -> {src} not found in {sql_file}")
        if not src and r["status"] != "blank":
            problems.append(f"{athena_file}.{r['athena_column']} is '{r['status']}' in column_map.csv but has no xform column")
        expr = src if src else "CAST(NULL AS varchar(1))"
        lines.append(f"  {expr:<40} AS [{r['athena_column']}]")
    for name, cond in [(view, "")] + [(v, f" AND {c}") for v, c in SPLITS.get(view, [])]:
        parts.append(f"CREATE OR ALTER VIEW {name} AS\nSELECT TOP (2147483647)\n" + ",\n".join(lines) +
                     f"\nFROM {table}\nWHERE include_flag = 1{cond}\nORDER BY {ORDER_BY[view]};\nGO")
        print(f"{name}: {len(cols)} columns")
assert not problems, "\n".join(problems)
(ETL / "sql" / "50_out_views.sql").write_text("\n".join(parts) + "\n", encoding="utf-8")
print("wrote", ETL / "sql" / "50_out_views.sql")
