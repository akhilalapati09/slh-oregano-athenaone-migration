# Rules catalogue

Every transformation has an ID. Shared rules are SQL functions in `etl/sql/05_rules.sql` (schema `xform`), used by all
three files. Field-specific mappings are CASE expressions in the `30/31/32_xform_*.sql` files. When a rule blanks a
value that PM had, or a crosswalk has no athena value, a row is written to `xform.issue` with the rule ID.

| Rule ID | Implemented in | Input → output | Examples | Issue logged when |
|---|---|---|---|---|
| R-TEXT | `xform.fn_text(s, len)` | trim, cut to athena length, empty → blank | `'  Smith '` → `Smith` | — |
| R-NOTES | `xform.fn_notes(s, len)` | line breaks/tabs → spaces, trim, cut | multi-line note → one line | — |
| R-DATE | `xform.fn_mdy(d)` | date → `MM/DD/YYYY` | `1984-03-07` → `03/07/1984` | — |
| R-PHONE | `xform.fn_phone(p)` | strip `( ) - . + space`, drop leading `1` on 11 digits, keep 7/10 digits | `+1 (503) 555-0142` → `5035550142`; `555-01` → blank | PM value present, result blank |
| R-PHONE-TYPE | `xform.fn_phone_kind(t)` | PM phone type → home / work / mobile / fax | `Business` → work; `Cell` → mobile | — |
| R-SSN | `xform.fn_ssn(s)` | digits only, exactly 9, placeholders blanked | `123-45-6789` → `123456789`; `000-00-0000` → blank | PM value present, result blank |
| R-STATE | `xform.fn_state(s)` | 2 letters, upper-cased, else blank | `or` → `OR`; `Oregon` → blank | PM value present, result blank |
| R-ZIP | `xform.fn_zip(z)` | dashes/spaces removed, max 10 | `97201-1234` → `972011234` | PM value present, result blank |
| R-SEX | `xform.fn_sex(s)` | M / F / U only | `X` → blank | PM value present, result blank |
| R-CONTACT-PREF | 30_xform_patient | PM text → Portal / Mobile Phone / Work Phone / Home Phone / Mail | `Cell phone` → `Mobile Phone` | unknown text |
| R-SEX-ORIENT | 30_xform_patient | kept only if one of athena's 6 values | | not an athena value |
| R-GENDER-ID | 30_xform_patient | kept only if one of athena's 9 values | | not an athena value |
| R-PRONOUN | 30_xform_patient | he/him, she/her, they/them | `she/her/hers` → `she/her` | unknown text |
| R-MARITAL | 30_xform_patient | Div→D, Mar→M, Sing→S, Wid→W, Sep→X, Partner→P, Unk→U; blank or any other text → U (Unknown) | `Married` → `M` | unknown text (sent as U) |
| R-PAT-STATUS | 30_xform_patient | Active→active; Inactive/Deceased→inactive; pstatus A/I/X | | unknown text |
| R-GUAR-REL | 30_xform_patient | → Self / Spouse / Grandparent / Child / Other | `Husband` → `Spouse` | — |
| R-EC-REL | 30_xform_patient | → SPOUSE / GUARDIAN / PARENT / CHILD / SIBLING / COUSIN / FRIEND / OTHER | `Mother` → `PARENT` | — |
| R-INS-TYPE | 31_xform_policy | Mental / Dental from policy type, else OrderForClaims 1→Primary, 2→Secondary | order 3 → excluded | — (record excluded with reason) |
| R-INS-DEDUP | 31_xform_policy | one included policy per patient per type: most recently modified | | — (older one excluded with reason) |
| R-REL-INSURED | 31_xform_policy | → athena 'Relationship To Insured' names; Self / Other / Unknown | `Wife` → `Spouse` | — |
| R-XW-DEPARTMENT | `xform.fn_xw('department', …)` | PM facility name → athena department (`ref/<client>/department.csv`) | | no athena value: PM name passed through |
| R-XW-PROVIDER | `xform.fn_xw('provider', …)` | PM provider → athena provider | | no athena value |
| R-XW-APPT-TYPE | `xform.fn_xw('appt_type', …)` | PM appointment type → athena type | | no athena value |
| R-XW-CARRIER | `xform.fn_xw('carrier_package', …)` | PM carrier name → athena Insurance Package ID | | no athena value (left blank) |
| R-XW-RACE / ETHNICITY / LANGUAGE / REFERRAL | `xform.fn_xw(...)` | PM description → athena value; PM value kept if not mapped; Race / Ethnicity 1 / Primary Language blank in PM → `Patient Declined` | | — (review with PM_E00_profile P2) |
| R-INCLUDE | 30/31/32 | record included or excluded with a reason | `obsolete chart`, `missing last name, first name or DOB`, `canceled`, `before cut-off date`, `tertiary or unknown order`, `older duplicate` | summarised in `etl.rule_stat` |

## Deliberate differences from the first version (sql/oregon_migration_queries/1_pm_extract PM_E01-E03)
| Change | Before | Now | Why |
|---|---|---|---|
| Patient State / ZIP in Demographicsmatch and Appointment | trimmed only | R-STATE / R-ZIP (as the insurance file already did) | one rule for all files (MAPPING.md open item 6) |
| Crosswalk fields | always PM name | athena value when mapped in `ref/<client>/*.csv`, else PM name + issue | mappings are data |
| Empty text | `''` | blank (NULL) | same in the exported file |
| Line breaks inside any text value | only notes were cleaned: a break in an address / ZIP / name split the record over two lines (1 patient + 6 policies broken in the old files) | R-TEXT and R-ZIP remove breaks in every field: 0 broken records | athena would misread split records |
| Long notes | the old queries returned `varchar(max)`, which sqlcmd exports truncated at **256 characters** (33 patient + 99 appointment notes cut) | exported in full up to athena's 4000 | data loss in the old files |

Regression (`python etl/tests/regression_vs_v1.py oregano`, run 5, 2026-11-18): all other values identical in all three files;
differences only in the columns above (Demographicsmatch: State 3, Zip 61, Guarantor ZIP 4, Notes 33; Patientinsurance:
ZIP 2; Appointment: Zip 1, Notes 99) plus the 7 records that were broken in the old files.

## Added 2026-11-18: encounters, providers, future/history appointments
| Rule / check | Step | What it does |
|---|---|---|
| R-INCLUDE (encounter) | 33 | PM visit included when its patient is included (`patient not found`, `patient excluded: ...`) |
| Encounter codes | 33 | ICD codes in ticket order; CPT + modifiers + units (`99213-25 x2`); voided lines and reversals left out |
| Provider worksheet scope | 34 | Doctors (1), Resources (6), Other providers (7), plus any PM entry used as provider by an included record |
| is_future | 32 | appointment on/after the run date -> `appointment_future.csv`, else `appointment_history.csv` |
| DQ-10 | 40 | providers on future appointments without an athena provider (blocking at go-live) |
| DQ-11 / DQ-12 | 40 | encounters with unmapped rendering provider / with no diagnosis and no procedure (informational) |

## Added 2026-11-18: EHR MRN (Clientrecordnumber file)
| Rule / check | Step | What it does |
|---|---|---|
| EHR link | export | EHR `ML.EXTID` rows in ID space MIK-NEUROLOGY (`EXTERNALSPACE 1488220451000640`, the PM interface) give the PM PatientId for each EHR person; `ML.PERSON.PATIENTID` is the chart MRN (`sql/tools/ehr_mrn_export.sql`) |
| File load | 22 | `etl/ehr_mrn.py`: needs columns `pm_patient_id`, `ehr_mrn` (`ehr_status` optional); blank keys, wrong-width rows, over-long values are counted and skipped; reload = truncate + insert. No file = empty table |
| R-EHR-MRN | 36 | patient must be included; EHR charts marked obsolete (`PSTATUS = O`, duplicates) are ignored when the patient also has a non-obsolete chart; exactly one MRN left = included, none = `no EHR chart linked`, 2+ = `linked to N EHR charts - review` (left out) |
| DQ-13 | 40 | crosswalk file not loaded (warning) |
| DQ-14 / DQ-15 / DQ-16 | 40 | included patients with no EHR chart / with 2+ charts / one EHR MRN on 2+ included patients (warnings) |

## Changed 2026-11-20: two record numbers per patient (Clientrecordnumber file)
| Rule / check | Step | What it does |
|---|---|---|
| Layout | 36 | athena spec has one Record Number Category / Client Record Number pair per row -> 2 rows per patient (`record_seq` 1, 2); key (patient_profile_id, record_seq) |
| R-OLD-PM-ID | 36 | row 1: custom field `Legacy Patient ID` = PM PatientId; included when the patient is included (blank PatientId = `no PM PatientId`) |
| R-EHR-MRN | 36 | row 2: custom field `Legacy EHR ID` = EHR chart MRN, rules unchanged; DQ-14/15/16 now look at row 2 only |
| R-EHR-MRN (demo) | 36 | 2026-11-23: same value also in Demographicsmatch `Record Number Category 2` / `Client Record Number 2` (extra custom field pair after the template, allowed by the athena spec); both blank when CRN row 2 is left out |
| Match key | 30 | `record_category` = `Legacy Patient ID` (was placeholder `MRN`) in Demographicsmatch, Patientinsurance, Appointments, Encounter history |
| Recon | 60 | crn source rows = 2 x patients |
