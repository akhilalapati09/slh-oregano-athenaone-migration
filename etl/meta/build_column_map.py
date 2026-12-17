"""Builds etl/meta/column_map.csv: athena file, order, athena column <- PM table.field + transformation.
Column order is parsed from the current queries (sql/oregon_migration_queries/1_pm_extract PM_E01-E03), so every output column is covered; the source and
rule per column come from the table below (transcribed from the SQL). Any column without an entry fails the build."""
import csv, re
from pathlib import Path

ROOT = Path(r"C:\Users\lovin\Akhil\Jobs\Oregano")
FILES = [("Demographicsmatch", "PM_E01_demographicsmatch.sql"), ("Patientinsurance", "PM_E02_patientinsurance.sql"),
         ("Appointment", "PM_E03_appointments_future.sql")]

PP, MED, BLANK = "PatientProfile", "MedLists", ("", "", "Blank - no PM source / set in athena")
TXT = "Trim, cut to athena length"
PATIENT = {
    "Patient ID": BLANK[0:2] + ("Blank - athena assigns it",),
    "Last Name": (PP, "Last", TXT + " (60)"), "First Name": (PP, "First", TXT + " (35)"),
    "Middle Name": (PP, "Middle", TXT + " (25)"), "Name Suffix": (PP, "Suffix", TXT + " (10)"),
    "Previous Last Name": (PP, "PreviousLastName", TXT + " (60)"),
    "Previous First Name": (PP, "PreviousFirstName", TXT + " (60)"),
    "Legal Sex": (PP, "Sex", "Kept only if M / F / U"),
    "DOB": (PP, "Birthdate", "Date -> MM/DD/YYYY"),
    "SSN": (PP, "SSN", "Digits only; must be 9 digits; placeholders 000000000/999999999/123456789 blanked"),
    "Address": (PP, "Address1", TXT + " (60)"), "Address Line 2": (PP, "Address2", TXT + " (60)"),
    "City": (PP, "City", TXT + " (30)"),
    "Home Phone": (PP, "Phone1..3: the Cell* number, else an untyped / message / second Home* number",
                   "Rule A (ONA lead 12/11): only when the PM home number went to Mobile (or the cell did); punctuation removed, "
                   "leading 1 dropped, kept only if 7/10 digits"),
    "Work Phone": (PP, "Phone1..3 where Phone?Type = Work*/Business*/Office*", "Same phone rule"),
    "Mobile Phone": (PP, "Phone1..3: the Home* number, else Cell*, else an untyped / message number",
                     "Rule A (ONA lead 12/11): PM home -> athena mobile; same phone rule"),
    "Provider Group": BLANK[0:2] + ("Blank - set in athena import parameters",),
}
DEMO = {
    "State or Province": (PP, "State", "Trim; kept only if 2 letters, upper-cased (R-STATE)"),
    "Zip Code": (PP, "Zip", "Dashes, spaces and line breaks removed (R-ZIP)"),
    "Country": (PP, "Country", "Trim"),
    "Contact Preference": (f"{PP} -> {MED}", "ContactByMId -> Description",
                           "Portal->Portal; Cell/Mobile->Mobile Phone; Work->Work Phone; Home/Phone->Home Phone; Mail->Mail; else blank"),
    "Sexual Orientation": (f"{PP} -> {MED}", "SexualOrientationID -> Description", "Kept only if one of athena's 6 values"),
    "Gender Identity": (f"{PP} -> {MED}", "GenderIdentityID -> Description", "Kept only if one of athena's 9 values"),
    "First Name Used": (PP, "Nickname", TXT + " (35); blank when equal to First Name (ONA lead 12/09)"),
    "Preferred Pronouns": (f"{PP} -> {MED}", "PronounMId -> Description", "he/him, she/her, they/them; else blank"),
    "Primary Department": (f"{PP} -> DoctorFacility", "FacilityId -> ListName", "PM name - NEEDS CROSSWALK"),
    "Registration Date": (PP, "Created", "Date -> MM/DD/YYYY"),
    "Usual Provider": (f"{PP} -> DoctorFacility", "DoctorId (Resp Provider) -> ListName", "PM name - NEEDS CROSSWALK"),
    "Race": (f"PatientRace -> {MED}", "1st PatientRaceMid -> Description (fallback PatientProfile.RaceMId)",
             "PM description - check vs athena list; blank -> Patient Declined"),
    "Race2": (f"PatientRace -> {MED}", "2nd PatientRaceMid -> Description", "PM description - check vs athena list"),
    "Race3": (f"PatientRace -> {MED}", "3rd PatientRaceMid -> Description", "PM description - check vs athena list"),
    "Ethnicity 1": (f"PatientEthnicity -> {MED}", "1st PatientEthnicityMid -> Description (fallback PatientProfile.EthnicityMId)",
                    "PM description - check vs athena list; blank -> Patient Declined"),
    "Primary Language": (f"{PP} -> Language / {MED}", "LanguageId -> ShortDescription (fallback PrefLanguageMId)",
                         "PM description - check vs athena list; blank -> Patient Declined"),
    "Marital Status": (f"{PP} -> {MED}", "MaritalStatusMId -> Description", "Div->D, Mar->M, Sing->S, Wid->W, Sep->X, Partner->P, Unk->U; blank / other -> U"),
    "Referral Source": (f"{PP} -> {MED}", "ReferenceSourceMId -> Description", "PM description - NEEDS CROSSWALK"),
    "Patient Status": (f"{PP} -> {MED}", "PatientStatusMId -> Description (fallback pstatus)", "Active->active; Inactive/Deceased->inactive; pstatus A->active, I/X->inactive"),
    "Employer name": ("Employer", "Name (via PatientProfile.EmployerId)", TXT + " (100)"),
    "Employer ID": BLANK,
    "Employer phone": ("Employer", "Phone1..2 (first non-fax)", "Same phone rule"),
    "Employer Address": ("Employer", "Address1", TXT + " (50)"),
    "Employer City": ("Employer", "City", TXT + " (30)"),
    "Employer State": ("Employer", "State", "2 letters upper-cased, else blank"),
    "Employer ZIP": ("Employer", "Zip", "Dashes removed (10)"),
    "Patient Relationship to Guarantor": (f"{PP} -> {MED}", "PatientSameAsGuarantor, PatientRelationToGuarantorMId -> Description",
                                          "Self / Spouse / Grandparent / Child / Other; no guarantor -> blank"),
    "Guarantor Last Name": ("Guarantor", "Last (via PatientProfile.GuarantorId)", TXT + " (60)"),
    "Guarantor First Name": ("Guarantor", "First", TXT + " (35)"),
    "Guarantor Middle Init./Name": ("Guarantor", "Middle", TXT + " (25)"),
    "Guarantor Name Suffix": ("Guarantor", "Suffix", TXT + " (10)"),
    "Guarantor DOB": ("Guarantor", "Birthdate", "Date -> MM/DD/YYYY"),
    "Guarantor SSN": ("Guarantor", "SSN", "Same SSN rule"),
    "Guarantor Address": ("Guarantor", "Address1", TXT + " (60)"),
    "Guarantor Address Line 2": ("Guarantor", "Address2", TXT + " (60)"),
    "Guarantor City": ("Guarantor", "City", TXT + " (30)"),
    "Guarantor State": ("Guarantor", "State", "2 letters upper-cased, else blank"),
    "Guarantor ZIP": ("Guarantor", "Zip", "Dashes removed (10)"),
    "Guarantor Phone": ("Guarantor", "Phone1..3", "Home, else mobile, else any non-fax; phone rule"),
    "Guarantor Employer Name": ("Guarantor -> Employer", "EmployerId -> Name", TXT + " (100)"),
    "Guardian Last Name": ("PatientRelationship -> PatientContacts", "Last (Type 5, IsGuardian = Y, first by ListOrder)", TXT + " (60)"),
    "Guardian First Name": ("PatientRelationship -> PatientContacts", "First (same guardian)", TXT + " (35)"),
    "Guardian Middle Init./Name": ("PatientRelationship -> PatientContacts", "Middle (same guardian)", TXT + " (25)"),
    "Guardian Name Suffix": ("PatientRelationship -> PatientContacts", "Suffix (same guardian)", TXT + " (10)"),
    "Emergency Contact Name": ("PatientRelationship -> PatientContacts", "First + ' ' + Last (Type 5, IsEmergencyContact = Y)", "Trim (50)"),
    "Emergency Contact Relationship": (f"PatientRelationship -> {MED}", "RelationshipTypeMId -> Description",
                                       "SPOUSE / GUARDIAN / PARENT / CHILD / SIBLING / COUSIN / FRIEND / OTHER"),
    "Emergency Contact Phone": ("PatientContacts", "Phone1..3", "Home, else work, else any; phone rule"),
    "Emergency Contact Mobile Phone": ("PatientContacts", "Phone1..3 where type Cell*/Mobile*", "Phone rule"),
    "Email": (PP, "EMailAddress", TXT + " (50)"),
    "Notes": (PP, "AlertNotes", "'Patient Alert Notes' box (ONA lead 12/11); line breaks/tabs -> spaces, cut to 4000"),
    "Deceased Date": (PP, "DeathDate", "Date -> MM/DD/YYYY"),
    "Notice of Privacy Given": (f"{PP} -> {MED}", "PrivacyPolicyAcknowledgementMId -> Description", "Y if starts with Y or contains 'Acknowledg', else blank"),
    "Date Notice of Privacy Given": (PP, "PrivacyPolicyAcknowledgementDate", "Date -> MM/DD/YYYY"),
    "Release of Billing Information": (f"{PP} -> {MED}", "ReleaseOfInformationIndicatorMId -> Description / ReleaseInfo", "Y if starts with Y or flag set"),
    "Effective Date of Release of Billing Information": (PP, "ReleaseOfInformationIndicatorDate", "Date -> MM/DD/YYYY"),
    "Assignment of Benefits": (f"{PP} -> {MED}", "BenefitAssignmentMId -> Description", "Y if starts with Y"),
    "Effective Date of Assignment of Benefits": (PP, "BenefitAssignmentDate", "Date -> MM/DD/YYYY"),
    "Record Number Category 1": ("(constant)", "@RecordCategory = 'Legacy Patient ID'", "Patient match key - athena custom field Legacy Patient ID"),
    "Client Record Number 1": (PP, "PatientId", "Patient match key"),
}
for k in ("Assigned Sex at Birth", "Homeless", "Agricultural Worker", "Veteran Status", "Public Housing", "School Based",
          "Homeless type", "Agricultural worker type", "Unconfirmed family size", "Unconfirmed family size declined",
          "Unconfirmed pay period", "Unconfirmed income per pay period", "Unconfirmed income declined",
          "Registration Department", "Homebound"):
    DEMO[k] = BLANK
INS = {
    "State": (PP, "State", "2 letters upper-cased, else blank"),
    "ZIP Code": (PP, "Zip", "Dashes removed (10)"),
    "Record Number Category 1": DEMO["Record Number Category 1"], "Client Record Number 1": DEMO["Client Record Number 1"],
    "Insurance Type": (f"PatientInsurance -> {MED}", "InsurancePolicyTypesMId -> Description, OrderForClaims",
                       "Mental / Dental from policy type; else OrderForClaims 1->Primary, 2->Secondary; 3+ dropped"),
    "athena Insurance Package ID": ("InsuranceCarriers -> ref.crosswalk", "Name -> carrier_package athena value",
                                    "Carrier crosswalk; blank until mapped - NEEDS CROSSWALK"),
    "Insurance Company Name": BLANK[0:2] + ("Blank - carrier name is sent as Plan Name (confirm)",),
    "Insurance Company ID": ("InsuranceCarriers", "ECSPayorId", "Trim (200) - electronic payer ID"),
    "Insurance Company Address 1": ("InsuranceCarriers", "Address1", TXT + " (100)"),
    "Insurance Company Address 2": ("InsuranceCarriers", "Address2", TXT + " (100)"),
    "Insurance Company City": ("InsuranceCarriers", "City", TXT + " (30)"),
    "Insurance Company State": ("InsuranceCarriers", "State", "2 letters upper-cased, else blank"),
    "Insurance Company Zip": ("InsuranceCarriers", "Zip", "Dashes/spaces removed (10)"),
    "Insurance Plan Name": ("InsuranceCarriers", "Name", TXT + " (200)"),
    "Insurance Plan ID": ("InsuranceCarriers", "InsuranceCarriersId", "PM internal id (confirm)"),
    "Insurance Member ID": ("PatientInsurance", "InsuredId", TXT + " (25)"),
    "Policy / Group Number": ("PatientInsurance", "GroupId", TXT + " (30)"),
    "Policy Issue Date": ("PatientInsurance", "InsCardEffectiveDate", "Date -> MM/DD/YYYY"),
    "Policy Expiration Date": ("PatientInsurance", "InsCardTerminationDate", "Date -> MM/DD/YYYY"),
    "Policy Notes": ("PatientInsurance", "Notes", "Line breaks -> spaces, cut to 1000"),
    "Patient's Relationship to Policy Holder": (f"PatientInsurance -> {MED}", "InsuredSameAsPatient, PatRelToInsuredMId -> Description",
                                                "Self / athena relationship names / Other / Unknown"),
    "Cancel Y/N": ("(constant)", "'N'", "Constant"),
    "Cancellation Notes": BLANK, "Patient Insurance ID": BLANK,
}
HOLDER = "Guarantor (if InsuredSameAsGuarantor) else PatientInsurance insured fields"
for col, fld, rule in (("Last Name", "Last", TXT + " (100)"), ("First Name", "First", TXT + " (35)"),
                       ("Middle Initial", "Middle", TXT + " (25)"), ("Suffix", "Suffix", TXT + " (10)"),
                       ("Sex", "Sex", "M/F only"), ("DOB", "Birthdate", "Date -> MM/DD/YYYY"), ("SSN", "SSN", "Same SSN rule"),
                       ("Address", "Address1", TXT + " (100)"), ("Address Line 2", "Address2", TXT + " (100)"),
                       ("City", "City", TXT + " (30)"), ("State", "State", "2 letters upper-cased"),
                       ("Zip", "Zip", "Dashes/spaces removed (10)")):
    INS[f"Policy Holder {col}"] = (HOLDER, fld, rule + "; only when relationship is not Self")
APPT = {
    "State or Province": DEMO["State or Province"], "Zip Code": DEMO["Zip Code"], "Country": DEMO["Country"],
    "Department": ("Appointments -> DoctorFacility", "FacilityId -> ListName", "PM name - NEEDS CROSSWALK"),
    "Provider Name": ("Appointments -> DoctorFacility", "DoctorId (else ResourceId) -> ListName", "PM name - NEEDS CROSSWALK"),
    "Appointment Type": ("Appointments -> ApptType", "ApptTypeId -> Name (fallback Appointments.Type)", "PM name - NEEDS CROSSWALK"),
    "Appointment Date": ("Appointments", "ApptStart", "Date -> MM/DD/YYYY"),
    "Start Time": ("Appointments", "ApptStart", "Time -> HH:MM (24h)"),
    "Duration": ("Appointments / ApptType", "Duration (else ApptStop - ApptStart, else ApptType.Duration)", "Minutes"),
    "Slot Length": BLANK,
    "Notes": ("Appointments", "Notes", "Line breaks/tabs -> spaces, cut to 4000"),
    "Appointment Cancel Reason": BLANK,
    "Record Number Category": DEMO["Record Number Category 1"], "Client Record Number": DEMO["Client Record Number 1"],
    "Appointment Record Number Category 1": BLANK, "Appointment Record Number 1": BLANK,
    "Show Notes on Schedule": ("(constant)", "'N'", "Constant"),
}

rows, missing = [], []
for athena_file, sql in FILES:
    text = (ROOT / "sql" / "oregon_migration_queries" / "1_pm_extract" / sql).read_text(encoding="utf-8-sig")
    select = text[text.index("SELECT", text.index("@RecordCategory")):]
    select = select[:re.search(r"^FROM ", select, re.M).start()]
    cols = re.findall(r"AS \[([^\]]+)\]", select)
    table = {"Demographicsmatch": {**PATIENT, **DEMO}, "Patientinsurance": {**PATIENT, **INS},
             "Appointment": {**PATIENT, **APPT}}[athena_file]
    for i, c in enumerate(cols, 1):
        if c not in table:
            missing.append((athena_file, c))
            continue
        t, f, r = table[c]
        rows.append({"athena_file": athena_file, "order": i, "athena_column": c, "pm_table": t, "pm_field": f,
                     "transformation": r, "status": "blank" if not t else ("needs crosswalk" if "CROSSWALK" in r else "mapped")})
    print(f"{athena_file}: {len(cols)} columns")
assert not missing, missing

# Demographicsmatch: athena allows extra custom field pairs after the template ("Record Number Category 2" / "Client
# Record Number 2"). Pair 2 = Legacy EHR ID; filled by the ETL from the EHR crosswalk (not in PM, so not in PM_E01).
_n = sum(r["athena_file"] == "Demographicsmatch" for r in rows)
for i, (c, t, f, r) in enumerate([
        ("Record Number Category 2", "(parameter)", "@EhrRecordCategory",
         "athena custom field Legacy EHR ID; blank when Client Record Number 2 is blank"),
        ("Client Record Number 2", "EHR ML.PERSON via ML.EXTID (ref.ehr_mrn)", "PATIENTID",
         "EHR chart MRN linked to PM PatientId, obsolete charts ignored; none / 2+ charts = blank (R-EHR-MRN)")], _n + 1):
    rows.append({"athena_file": "Demographicsmatch", "order": i, "athena_column": c, "pm_table": t, "pm_field": f,
                 "transformation": r, "status": "mapped"})

# Files with no athena import template (agreed format): column order is defined here, not parsed from the PM_E queries.
PV, DF = "PatientVisit", "DoctorFacility"
EXTRA = {
    "EncounterHistory": [
        ("Record Number Category", "(parameter)", "@RecordCategory", "Same match key as the other files"),
        ("Client Record Number", PP, "PatientId", "Same match key as the other files"),
        ("Last Name", PP, "Last", TXT + " (60)"), ("First Name", PP, "First", TXT + " (35)"),
        ("DOB", PP, "Birthdate", "Date -> MM/DD/YYYY"), ("Legal Sex", PP, "Sex", "Kept only if M / F / U"),
        ("Encounter ID", PV, "PatientVisitId", "PM id as text"),
        ("Ticket Number", PV, "TicketNumber", TXT + " (50)"),
        ("Encounter Date", PV, "Visit", "Date -> MM/DD/YYYY"),
        ("Department", f"{PV} -> {DF}", "FacilityId -> ListName", "PM name - NEEDS CROSSWALK"),
        ("Rendering Provider", f"{PV} -> {DF}", "DoctorId -> ListName", "PM name - NEEDS CROSSWALK"),
        ("Referring Provider", f"{PV} -> {DF}", "ReferringDoctorId -> ListName", TXT + " (100)"),
        ("Referring Provider NPI", f"{PV} -> {DF}", "ReferringDoctorId -> NPI", TXT + " (10)"),
        ("Billing Company", f"{PV} -> {DF}", "CompanyId -> ListName", TXT + " (100)"),
        ("Financial Class", f"{PV} -> {MED}", "FinancialClassMId -> Description", TXT + " (100)"),
        ("Primary Insurance", f"{PV} -> InsuranceCarriers", "PrimaryInsuranceCarriersId -> Name", TXT + " (100)"),
        ("Diagnosis Codes", "PatientVisitDiags", "Code (else ICD9Code), by ListOrder", "'; '-separated, cut to 4000"),
        ("Diagnosis Descriptions", "PatientVisitDiags", "Description, by ListOrder", "'; '-separated, each cut to 200"),
        ("Procedure Codes", f"PatientVisitProcs -> {MED}", "CPTCode (else Code) + Modifier1-4MId -> Code + Units",
         "'CPT-MOD xUnits; ...'; voided lines and reversals left out"),
        ("Procedure Descriptions", "PatientVisitProcs", "Description, by ListOrder", "'; '-separated, each cut to 200"),
        ("Total Charges", "PatientVisitProcs", "SUM(TotalFee) of non-voided lines", "2 decimals"),
        ("Encounter Description", PV, "Description", TXT + " (255)")],
    "ProviderWorksheet": [
        ("PM Provider ID", DF, "DoctorFacilityId", "PM id as text"),
        ("PM Provider Type", DF, "Type", "1 Doctor, 2 Facility, 3 Referring doctor, 5 Company, 6 Resource, 7 Other provider"),
        ("Active", DF, "Inactive", "Y / N"),
        ("PM Name (crosswalk key)", DF, "ListName", "Trim - the provider crosswalk key used by all files"),
        ("Last Name", DF, "Last", TXT + " (60)"), ("First Name", DF, "First", TXT + " (35)"),
        ("Middle Name", DF, "Middle", TXT + " (25)"), ("Suffix", DF, "Suffix", TXT + " (10)"),
        ("NPI", DF, "NPI", TXT + " (10)"),
        ("Specialty", f"{DF} -> {MED}", "SpecialtyMId -> Description", TXT + " (100)"),
        ("Patients (usual provider)", PP, "DoctorId (Resp Provider)", "Count of included patients"),
        ("Appointments (all)", "Appointments", "DoctorId (else ResourceId)", "Count of included appointments"),
        ("Future Appointments", "Appointments", "DoctorId (else ResourceId), ApptStart >= run date", "Count"),
        ("Encounters", PV, "DoctorId", "Count of included encounters"),
        ("Last Seen", "Appointments / PatientVisit", "MAX(ApptStart, Visit)", "Date -> MM/DD/YYYY"),
        ("athena Provider", "ref.crosswalk", "provider: PM name -> athena value", "Blank = to fill in (NEEDS CROSSWALK)")],
    "Clientrecordnumber": [   # athena CRN import: 1 pair per row -> 2 rows per patient (Legacy Patient ID, Legacy EHR ID)
        ("Patient ID", "", "", "Blank - athena assigns it"),
        ("Last Name", PP, "Last", "Same as Demographicsmatch (match key)"),
        ("First Name", PP, "First", "Same as Demographicsmatch (match key)"),
        ("Middle Name", PP, "Middle", "Same as Demographicsmatch"),
        ("Legal Sex", PP, "Sex", "Same as Demographicsmatch"),
        ("DOB", PP, "Birthdate", "Same as Demographicsmatch (match key)"),
        ("SSN", PP, "SSN", "Same as Demographicsmatch"),
        ("Address", PP, "Address1", "Same as Demographicsmatch"),
        ("Address Line 2", PP, "Address2", "Same as Demographicsmatch"),
        ("City", PP, "City", "Same as Demographicsmatch"),
        ("State", PP, "State", "Same as Demographicsmatch (R-STATE)"),
        ("ZIP Code", PP, "Zip", "Same as Demographicsmatch (R-ZIP)"),
        ("Home Phone", PP, "Phone1..3", "Same as Demographicsmatch"),
        ("Work Phone", PP, "Phone1..3", "Same as Demographicsmatch"),
        ("Mobile Phone", PP, "Phone1..3", "Same as Demographicsmatch"),
        ("Provider Group", "", "", "Blank - set in athena import parameters"),
        ("Record Number Category", "(parameter)", "@RecordCategory / @EhrRecordCategory",
         "Row 1: athena custom field Legacy Patient ID; row 2: athena custom field Legacy EHR ID"),
        ("Client Record Number", f"{PP} / EHR ML.PERSON via ML.EXTID (ref.ehr_mrn)", "PatientId / PATIENTID",
         "Row 1: PM PatientId (R-OLD-PM-ID); row 2: EHR chart MRN linked to PM PatientId, obsolete charts ignored, "
         "2+ charts = left out (R-EHR-MRN)")],
}
for athena_file, cols in EXTRA.items():
    for i, (c, t, f, r) in enumerate(cols, 1):
        rows.append({"athena_file": athena_file, "order": i, "athena_column": c, "pm_table": t, "pm_field": f,
                     "transformation": r,
                     "status": "blank" if not t else "needs crosswalk" if "CROSSWALK" in r else "mapped"})
    print(f"{athena_file}: {len(cols)} columns")
out = ROOT / "etl" / "meta" / "column_map.csv"
out.parent.mkdir(parents=True, exist_ok=True)
with out.open("w", newline="", encoding="utf-8-sig") as f:          # BOM so Excel opens it as UTF-8
    w = csv.DictWriter(f, fieldnames=list(rows[0]))
    w.writeheader(); w.writerows(rows)
from collections import Counter
print("wrote", out, len(rows), "rows |", dict(Counter((r["athena_file"], r["status"]) for r in rows)))
