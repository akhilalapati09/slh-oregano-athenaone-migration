# Oregano: athenaPractice PM → athenaOne mapping specification

Source: PM database `athenapm_oregano` (athenaPractice 25.0, SQL Server, schema `dbo`), restored READ_ONLY on AWS.
Target: athenaOne import files **Demographicsmatch** (91 cols), **Patientinsurance** (50 cols), **Appointment** (30 cols).
Queries: `PM_E01_demographicsmatch.sql`, `PM_E02_patientinsurance.sql`, `PM_E03_appointments_future.sql`. Column names and order match
the athena header sheets exactly. Column counts were verified against the restored database (91 / 50 / 30).

This document describes what the queries do **today**. If a query changes, update this file in the same commit.

---

## 1. Which records go into each file

| File | One row per | Included | Excluded |
|---|---|---|---|
| Demographicsmatch | patient (`PatientProfile`) | every patient chart | **obsolete / duplicate charts**: status description starts with `Obsolete`, or `pstatus = 'O'` |
| Patientinsurance | patient × insurance type | **active** policies: `Inactive = 0` and card termination date empty or today/later | inactive or terminated policies; **tertiary and beyond** (athena imports only primary + secondary); obsolete charts |
| Appointment | appointment | **future patient appointments**: `ApptKind = 1`, not canceled, start date today or later | past appointments, canceled appointments, non-patient calendar blocks, obsolete charts |

Insurance de-duplication: athena allows one active policy per type. If PM has several for the same patient and type,
the **most recently modified** one wins (`LastModified`, then highest `PatientInsuranceId`).

## 2. Rules applied to every file

| Rule | What the query does | Example |
|---|---|---|
| **Patient match key** | `Record Number Category` = `'MRN'` (placeholder, `@RecordCategory`) and `Client Record Number` = `PatientProfile.PatientId`. Same in all 3 files so athena links insurance and appointments to the patient. | `MRN` / `100234` |
| `Patient ID` | Always blank: athena assigns it on import | |
| **Text** | Leading/trailing spaces trimmed, cut to the athena field length | name > 60 chars → first 60 |
| **Dates** | `MM/DD/YYYY` | `1984-03-07` → `03/07/1984` |
| **Phones** | Remove `( ) - . + space`; drop a leading `1` on 11 digits; keep only if exactly **7 or 10 digits**, else blank | `+1 (503) 555-0142` → `5035550142`; `555-01` → blank |
| Phone type | PM `Phone1..3` + type: `Home*` → Home; `Work*/Business*/Office*` → Work; `Cell*/Mobile*` → Mobile | |
| **SSN** | Dashes/spaces removed; kept only if 9 digits and not a placeholder (`000000000`, `999999999`, `123456789`) | `123-45-6789` → `123456789` |
| **Sex** | Kept only if `M`, `F` or `U`, else blank | |
| **Coded values** | Emitted only when they match an athena valid value, otherwise **blank** (so the import does not fail) | see section 4 |
| **Notes** | Line breaks and tabs replaced by spaces (keeps the delimited file intact); cut to 4000 (1000 for policy notes) | |
| **No PM source** | Column is blank (never the text `NULL`) | |
| Locking | `READ UNCOMMITTED`: irrelevant on the read-only restore, kept so the same SQL can run on a live PM server | |

## 3. Demographicsmatch: column mapping

Only columns with a source or a rule are listed; every other athena column is emitted **blank** (see the end of this section).

| athena column | PM source | Transformation |
|---|---|---|
| Last / First / Middle Name, Name Suffix | `PatientProfile.Last / First / Middle / Suffix` | trim; 60 / 35 / 25 / 10 |
| Previous Last / First Name | `PatientProfile.PreviousLastName / PreviousFirstName` | trim; 60 |
| Legal Sex | `PatientProfile.Sex` | M/F/U only |
| DOB | `PatientProfile.Birthdate` | MM/DD/YYYY |
| SSN | `PatientProfile.SSN` | SSN rule |
| Address, Address Line 2, City | `PatientProfile.Address1 / Address2 / City` | trim; 60 / 60 / 30 |
| State or Province, Zip Code, Country | `PatientProfile.State / Zip / Country` | trim only ⚠ see open item 6 |
| Home / Work / Mobile Phone | `PatientProfile.Phone1..3` + `Phone1..3Type` | phone rule |
| Contact Preference | `ContactByMId` → MedLists | text match: Portal → `Portal`; Cell/Mobile → `Mobile Phone`; Work → `Work Phone`; Home or `Phone` → `Home Phone`; Mail (not e-mail) → `Mail`; else blank |
| Sexual Orientation | `SexualOrientationID` → MedLists | passed through only if exactly one of athena's 6 values, else blank |
| Gender Identity | `GenderIdentityID` → MedLists | passed through only if exactly one of athena's 9 values, else blank |
| First Name Used | `PatientProfile.Nickname` | trim; 35 |
| Preferred Pronouns | `PronounMId` → MedLists | starts with he/him, she/her, they/them → that value; else blank |
| Primary Department | `FacilityId` → `DoctorFacility.ListName` | **PM name; needs crosswalk** |
| Registration Date | `PatientProfile.Created` | MM/DD/YYYY |
| Usual Provider | `DoctorId` (Resp Provider) → `DoctorFacility.ListName` | **PM name; needs crosswalk** |
| Race, Race2, Race3 | `PatientRace` → MedLists (first 3 in entry order); Race falls back to `RaceMId` | **PM descriptions; check against athena race list**. Race blank in PM → `Patient Declined` (Race2/3 stay blank) |
| Ethnicity 1 | first `PatientEthnicity` row → MedLists (fallback `PatientProfile.EthnicityMId`) | **PM description; check against athena list**. Blank in PM → `Patient Declined` |
| Primary Language | `LanguageId` → `Language.ShortDescription`, else `PrefLanguageMId` → MedLists | **PM description; check against athena list**. Blank in PM → `Patient Declined` |
| Marital Status | `MaritalStatusMId` → MedLists | Div→`D`, Mar→`M`, Sing→`S`, Wid→`W`, Sep→`X`, *Partner*→`P`, Unk→`U`; blank or any other text → `U` (Unknown) |
| Referral Source | `ReferenceSourceMId` → MedLists | **PM description; needs crosswalk** |
| Patient Status | `PatientStatusMId` → MedLists, else `pstatus` | Act→`active`; Inact/Deceased→`inactive`; `pstatus` A→active, I/X→inactive |
| Employer name / Address / City | `Employer.Name / Address1 / City` (via `EmployerId`) | trim; 100 / 50 / 30 |
| Employer State / ZIP / phone | `Employer.State / Zip / Phone1..2` | State: 2 letters upper-cased else blank; ZIP: dashes removed; phone rule (first non-fax) |
| Patient Relationship to Guarantor | `PatientSameAsGuarantor`, `PatientRelationToGuarantorMId` → MedLists | same-as-guarantor or Self → `Self`; Spouse/Husband/Wife → `Spouse`; Grandparent/-mother/-father → `Grandparent`; other Grand* → `Other`; Child/Son/Daughter → `Child`; anything else → `Other`; no guarantor → blank |
| Guarantor name, DOB, SSN, address | `Guarantor.*` (via `GuarantorId`) | same text / date / SSN rules; State 2 letters; ZIP dashes removed |
| Guarantor Phone | `Guarantor.Phone1..3` | home, else mobile, else any non-fax |
| Guarantor Employer Name | `Guarantor.EmployerId` → `Employer.Name` | trim; 100 |
| Guardian name | `PatientRelationship` (Type 5, `IsGuardian='Y'`) → `PatientContacts` | first by list order; trim |
| Emergency Contact Name | `PatientRelationship` (Type 5, `IsEmergencyContact='Y'`) → `PatientContacts` | `First Last`; 50 |
| Emergency Contact Relationship | contact's `RelationshipTypeMId` → MedLists | Spouse/Husband/Wife/Partner→`SPOUSE`; Guardian→`GUARDIAN`; Mother/Father/Parent→`PARENT`; Son/Daughter/Child→`CHILD`; Brother/Sister/Sibling→`SIBLING`; Cousin→`COUSIN`; Friend→`FRIEND`; Grand* and anything else→`OTHER` |
| Emergency Contact Phone / Mobile | `PatientContacts.Phone1..3` | home, else work, else any / mobile |
| Email | `PatientProfile.EMailAddress` | trim; 50 |
| Notes | `PatientProfile.AlertNotes` ("Patient Alert Notes" box; ONA lead 12/11 - was ProfileNotes) | notes rule; 4000 |
| Deceased Date | `PatientProfile.DeathDate` | MM/DD/YYYY |
| Notice of Privacy Given (+ date) | `PrivacyPolicyAcknowledgementMId` → MedLists, `PrivacyPolicyAcknowledgementDate` | `Y` if description starts Y or contains "Acknowledg"; else blank |
| Release of Billing Information (+ date) | `ReleaseOfInformationIndicatorMId` → MedLists or `ReleaseInfo` flag, `ReleaseOfInformationIndicatorDate` | `Y` if description starts Y or flag set |
| Assignment of Benefits (+ date) | `BenefitAssignmentMId` → MedLists, `BenefitAssignmentDate` | `Y` if description starts Y |
| Record Number Category 1 / Client Record Number 1 | `@RecordCategory` / `PatientProfile.PatientId` | match key |

**Always blank (no PM source, or set during import):** Patient ID, Provider Group, Assigned Sex at Birth, Homeless,
Agricultural Worker, Veteran Status, Public Housing, School Based, Homeless type, Agricultural worker type, the 6
*Unconfirmed family size / income* columns, Registration Department, Employer ID, Homebound.

## 4. Patientinsurance: column mapping

| athena column | PM source | Transformation |
|---|---|---|
| Patient name, Legal Sex, DOB, SSN, phones, address | `PatientProfile` | same rules as Demographicsmatch; State 2 letters upper-cased; ZIP dashes removed |
| Record Number Category 1 / Client Record Number 1 | `@RecordCategory` / `PatientId` | match key |
| **Insurance Type** | `InsurancePolicyTypesMId` → MedLists, `OrderForClaims` | description contains Mental → `Mental`; Dental → `Dental`; else `OrderForClaims` 1 → `Primary`, 2 → `Secondary`; 3+ → **row dropped** ⚠ open item 1 |
| athena Insurance Package ID | none | **blank**; athena matches on plan name + carrier address + payer ID ⚠ open item 3 |
| Insurance Company Name | none | blank ⚠ open item 7 |
| Insurance Company ID | `InsuranceCarriers.ECSPayorId` | trim; 200 (electronic payer ID) |
| Insurance Company Address 1/2, City | `InsuranceCarriers.Address1 / Address2 / City` | trim; 100 / 100 / 30 |
| Insurance Company State / Zip | `InsuranceCarriers.State / Zip` | 2 letters upper-cased / dashes and spaces removed |
| Insurance Plan Name | `InsuranceCarriers.Name` | trim; 200 |
| Insurance Plan ID | `InsuranceCarriers.InsuranceCarriersId` | PM internal id ⚠ open item 7 |
| Insurance Member ID | `PatientInsurance.InsuredId` | trim; 25 |
| Policy / Group Number | `PatientInsurance.GroupId` | trim; 30 |
| Policy Issue / Expiration Date | `InsCardEffectiveDate / InsCardTerminationDate` | MM/DD/YYYY |
| Policy Notes | `PatientInsurance.Notes` | line breaks → spaces; 1000 |
| **Patient's Relationship to Policy Holder** | `InsuredSameAsPatient`, `PatRelToInsuredMId` → MedLists, guarantor flags | insured = patient or `Self*` → `Self`; exact athena names (Spouse, Child, Mother, …, 20 values) passed through; Spouse/Husband/Wife → `Spouse`; Grand*child/son/daughter → `Grandchild`; other Grand* → `Grandparent`; Step* → `Stepson or Stepdaughter`; Child/Son/Daughter → `Child`; Employ* → `Employee`; Partner → `Life Partner`; other text → `Other`; insured = guarantor = patient → `Self`; nothing → `Unknown` |
| Policy Holder name, sex, DOB, SSN, address | **Guarantor** when the policy says insured = guarantor, else the insured fields on `PatientInsurance` | only filled when relationship ≠ Self; same text/date/SSN rules; sex M/F only |
| Cancel Y/N | constant | `N` |
| Provider Group, Cancellation Notes, Patient Insurance ID | none | blank |

## 5. Appointment: column mapping

| athena column | PM source | Transformation |
|---|---|---|
| Patient name, Legal Sex, DOB, SSN, address, phones | `PatientProfile` via `Appointments.OwnerId` | same rules as Demographicsmatch (State/ZIP trim only) |
| **Department** | `Appointments.FacilityId` → `DoctorFacility.ListName` | **PM name; needs crosswalk** |
| **Provider Name** | `DoctorId`, else `ResourceId` → `DoctorFacility.ListName` | **PM name; needs crosswalk** |
| **Appointment Type** | `ApptTypeId` → `ApptType.Name`, else `Appointments.Type` | **PM name; needs crosswalk** |
| Appointment Date | `Appointments.ApptStart` | MM/DD/YYYY |
| Start Time | `Appointments.ApptStart` | 24-hour `HH:MM` |
| Duration | `Duration` (if not 0), else minutes between `ApptStart` and `ApptStop`, else `ApptType.Duration` | minutes |
| Notes | `Appointments.Notes` | notes rule; 4000 |
| Record Number Category / Client Record Number | `@RecordCategory` / `PatientId` | match key |
| Show Notes on Schedule | constant | `N` |
| Slot Length, Appointment Cancel Reason, Appointment Record Number Category 1, Appointment Record Number 1 | none | blank |

## 6. Values that need an athena crosswalk before the full load

These leave the queries as **PM names**. athena accepts only its own names or IDs, so each needs a PM → athena table.
`sql/library/map_01_crosswalk_sources.sql` lists every PM value with usage counts and an empty athena column to fill.

| PM value | Used in | Crosswalk source query |
|---|---|---|
| Department (facility) | Demographicsmatch *Primary Department*, Appointment *Department* | map_01, result 1 |
| Provider | Demographicsmatch *Usual Provider*, Appointment *Provider Name* | map_01, result 2 |
| Appointment type | Appointment *Appointment Type* | map_01, result 3 |
| Insurance carrier → athena Insurance Package ID | Patientinsurance | map_01, result 4 |
| Race, Ethnicity, Language, Referral Source | Demographicsmatch | `PM_E00_profile.sql` P2 (descriptions + counts) |

## 7. Open items and assumptions to confirm

| # | Item | Why it matters | How to check |
|---|---|---|---|
| 1 | `OrderForClaims` 1 = Primary, 2 = Secondary (the data dictionary gives no description) | wrong mapping swaps primary/secondary | `PM_E00_profile.sql` P3 |
| 2 | ~~`@RecordCategory = 'MRN'` placeholder~~ RESOLVED 2026-11-20: athena custom field `Legacy Patient ID` (PM PatientId); EHR MRN goes to custom field `Legacy EHR ID` | both fields must exist in athena (Gear > Practice Manager > Custom Fields) before import | DONE 2026-11-23: client created both (Legacy Patient ID = field 1, Legacy EHR ID = field 21) |
| 3 | athena Insurance Package ID is blank | athena falls back to name/address/payer matching, which has a lower match rate | fill from map_01 result 4 |
| 4 | `PatientRelationship.RelatedPartyId` points to `PatientContacts` for Type 5 | guardian / emergency contact could be empty or wrong | `PM_E00_profile.sql` P5 (match rate) |
| 5 | Coded values are matched on PM description text | an unusual PM description falls to blank / Other | review `PM_E00_profile.sql` P2 output |
| 6 | **Inconsistency:** Demographicsmatch and Appointment emit patient State/ZIP **trimmed only**; Patientinsurance upper-cases State (2 letters) and removes dashes from ZIP | the same patient can be sent with `or` / `97201-1234` in one file and `OR` / `972011234` in another | decide one rule; recommend the Patientinsurance rule in all 3 files |
| 7 | Insurance Company Name blank, carrier name sent as **Plan Name**; Plan ID = PM internal carrier id | confirm this is how athena expects carrier vs plan for this client | athena import spec / implementation |
| 8 | Future appointments use the server date (`GETDATE()`) as "today" | on the restored copy, "future" means after the run date, not after the backup date | confirm the cut-off date for go-live |
