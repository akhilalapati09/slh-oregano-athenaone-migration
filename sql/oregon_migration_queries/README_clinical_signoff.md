# Oregon — athenaFlow EHR clinical extraction: segments for client sign-off

What we will read from the athenaFlow EHR (Oracle, schema `ML`, read-only login `ONASMARTLINKS`) and load into athenaOne.
Files used for this sign-off (full pack layout in [README.md](README.md)):
```
3_ehr_extract/   EHR_S00..S10  what we pull, one file per clinical segment              (ONA0067, per patient, PHI)
4_ehr_audit/     EHR_A0..A5    EHR-side audit: access, ID spaces, locations, linkage, privacy (ONA0067, counts only)
2_pm_audit/      PM_A1         PM-side audit on the PM database: facility scope, cross-facility visits (counts only)
                 PM_A2         EHR link per facility + crosswalk orphans (migration database, after ETL; counts only)
```
Run order: `EHR_A0` (access) → `EHR_A1`–`A5` + `PM_A1`–`A2` (audit evidence, location allowlist) → client signs section 5 and 6
→ segments `EHR_S00`–`S10` reviewed on sample patients → extraction.

Each segment is one SQL file in `3_ehr_extract/`. The athena column names in the output are the exact athena import-spec
headers; columns starting with `src_` are trace columns (not sent to athena); `include_flag` / `exclude_reason` show
what a rule did to each row.

**How to review a segment:** on ONA0067, SQL Developer, connection `cpoemr`: open the file, F5, enter a PM PatientId of a
patient you know well, and compare the result with that chart in athenaFlow. **Output contains PHI — review on ONA0067
only; do not copy, screenshot or email results.** Queries marked "lookup only" contain no patient data.

## 1. Segments

| # | File | Clinical data | athena import (spec) | athenaFlow source | Window |
|---|---|---|---|---|---|
| 00 | `EHR_S00_patient_scope.sql` | Patient scope + match keys | (all files) `Legacy Patient ID` + PM PatientId, name, DOB | `EXTID` (PM ID space) → `PERSON` | all PM-linked |
| 01 | `EHR_S01_problems.sql` | Problem list | Problems | `PROBLEM` → `MASTERDIAGNOSIS` | all (active + inactive) |
| 02 | `EHR_S02_medications.sql` | Medication list | Medication | `MEDICATE` | all (active + stopped) |
| 03 | `EHR_S03_allergies.sql` | Allergies | Allergies (+ Notesfield ALLERGY) | `ALLERGY` | all (active → status 1, stopped → status 0) |
| 04 | `EHR_S04_immunizations.sql` | Immunizations | Immunization | `IMMUNIZATION` | lifetime |
| 05 | `EHR_S05_vitals.sql` | Vitals | Vitals | `OBS` → `OBSHEAD` | all |
| 06 | `EHR_S06_social_history.sql` | Social history | Notesfield SOCIALHISTORY | `OBS` → `OBSHEAD` | every recorded value |
| 07 | `EHR_S07_family_history.sql` | Family history | Notesfield FAMILYHISTORY | `FAMILYHEALTHHISTORY`, `PROBLEM` 'FH OF' | lifetime |
| 08 | `EHR_S08_surgical_history.sql` | Surgical history | Surgicalhistory (+ Notesfield) | `PROBLEM` 'S/P' | lifetime |
| 09 | `EHR_S09_documents_index.sql` | Clinical documents (index) | Document | `DOCUMENT` → `DOCTYPES`, `LOCREG`, `USR` | all |
| 10 | `EHR_S10_document_text_and_audit_trail.sql` | Document content → PDF | Document (the PDF at Document Link) | `DOCDATA` (+ addenda) | per document |

**Same as the Allscripts encounter-notes flow:** Allscripts → patients, signed encounters, note sections (HPI, history,
allergies, meds, ROS, vitals, exam, assessment & plan), PDFs per encounter, web messages. athenaFlow stores each note as
one signed document, so the note sections arrive inside the document text (segments 09–10: visit notes, phone notes /
secure messages, results), and the chart lists that athena imports as structured data come from their own tables
(segments 01–08).

## 2. Rules that apply to every segment

| Rule | Meaning |
|---|---|
| Patient scope | Only PM patients **included by the PM migration** are requested (gate 1, section 6), and only EHR charts linked to that PM PatientId (ID space MIK-NEUROLOGY), `ISPATIENT = Y`. A duplicate chart marked obsolete (`PSTATUS O`) is skipped when the patient has a live chart. |
| Patient match | Every athena file carries `Record Number Category 1 = Legacy Patient ID`, `Client Record Number 1 = PM PatientId`, plus last/first name, DOB, sex. Address/SSN/phone are not repeated (minimum necessary; the patient already exists from Demographicsmatch). |
| Current version only | `PROBLEM`, `MEDICATE`, `ALLERGY`, `OBS` keep a change history; only the current row is read (`XID = 1e35`) and rows filed in error (`CHANGE 10/11/12`) are skipped. Problems, medications and allergies REMOVED from the list (last row `CHANGE 0`, no newer row) are read too, as inactive, with include_flag ASK (D2). |
| Window | **Full history - no date limit** (decision 2026-11-20, replaces the earlier 5-year window). |
| Nothing silently dropped | Every clinical row is returned. Rows athena cannot take as structured data (uncoded, supplies, declined vaccines, unsigned / unmapped / other-organization documents) come back with `include_flag N` + the reason and where they go (Notesfield or review). Only true non-data is left out: rows filed / entered in error, deleted rows, and superseded old versions of an edited entry (the new version is its own row). |
| Dates | `MM/DD/YYYY`; document date/time `MM/DD/YYYY HH24:MI` (EMR clinical date = microseconds since 01/01/1960). |
| Audit trail | Every row carries `src_` trace columns: EHR record ID, the signed note it was entered in and that note's location of care, who signed it, database created / updated time. Documents also carry origin (internal / external sender), confidentiality type, the document ID users see in athenaFlow, and the full created / edited / signed history (segment 10 Query B). |
| Not coded → note | athena rejects structured rows without a code it knows, so uncoded problems / medications / allergies / surgeries / vaccines go to the matching Notesfield section as text instead of being lost (`include_flag N` + reason). |

## 3. Expected volume (~98k PM-linked patients; from the profiling run 2026-11-19)

| Segment | Rows (approx.) |
|---|---|
| Problems (current) | ≤ 828k (all current rows) |
| Medications (current) | ≤ 697k |
| Allergies (current) | > 128k (128k was active only; full count from the first run) |
| Vitals (all years) | > 1.1M readings (5-year count was 1.1M; full count comes from the first run) |
| Documents (all years, signed) | up to ~9.97M / 26.4 GB text (whole EHR) before PM-link, type and location scoping |

## 4. Document type → athena Document Category (segment 09, `dmap`)

| athena category | athenaFlow document types |
|---|---|
| Encounter Document - Progress Note | Office Visit, Telehealth, Virtual Check In, Progress Note - Exp, Transcription, Clinical Visit Summary |
| Encounter Document - Procedure Documentation | Office Procedure, 6 Minute Walk |
| Clinical Document - Consult Note | Consult, Consultation Report, Clinic Consult |
| Clinical Document - Operative Note | Operative Report, Hospital Procedure Report |
| Clinical Document - Admission/Discharge Summary | Hospital Discharge Summary, Hospital Admission, Hospital History & Physical |
| Clinical Document - Emergency/Urgent Care | Emergency Report |
| Clinical Document | Hospital Progress Note, Home Care Report, Rehab Report, Social Work Report, Cancer Care Alliance, Internal Other, External Other, Note to Chart, Care Plan, Clinical Summary |
| Lab Result | Lab Report, Pathology Report, Cytology Report, Outside Lab Reports |
| Imaging/Diagnostic Result | Imaging Report, Imaging Document, Outside Imaging Reports, Diagnostic Report Other, Vascular Studies, Echos, EKG Report, PFT, Sleep Studies, Sleep Lab, Ancillary Report |
| Medical Record Document - Historical Medical Record | Outside Medical Records |
| Medical Record Document - Vaccination Record | Immunizations |
| Phone Message | Phone Note, Secure Message, Rx Refill, Pharmacy Responses, Rx Cancel |
| Prescription - Prior Authorization Request | Prior Authorization |
| Admin - Consent | Signed Consents, Medical Consents |
| Admin - Signed Forms & Letters | Letter, Medical Letters, Clinic Letter, Internal / External Correspondence, Patient Education Correspondence, Patient Portal Eform, Disability, Workers Comp |
| (added to parent note) | Append (addenda) |
| **Not migrated** | Clinical Lists Update, Replaced Document, Filed in Error, Registration Update, ZZZ ERROR, zzDoNotUse, Printed EPCS, Omnibus, PCP - Referring Provider |
| **Client to decide (D9)** | Preload, Handout, CHADIS, WCE, Research Visit, Photographs, ezAccess |

Any document type not in this table is reported as `UNMAPPED` and not loaded until it is added.

## 5. Audit: proving we migrate this practice's patients and data — and nothing else

**Three gates, each with evidence:**

| Gate | What it guarantees | How it is enforced | Evidence (counts, no patient data) |
|---|---|---|---|
| 1. PM scope | Only patients of the PM facilities | The extractor requests only PM PatientIds included by the PM migration (non-obsolete PM patients of `athenapm_oregano`) | `2_pm_audit/PM_A1_facility_scope.sql` P1, `PM_A2_ehr_link.sql` L1–L2 |
| 2. Patient link | The right EHR chart per patient, one-to-one | EHR chart must carry that PM PatientId in the PM ID space; 2+ live charts → left out for review; obsolete duplicates skipped | `EHR_A4` Query A, PM P1 (2+ charts) |
| 3. Document ownership | Only documents a practice user owns or signed (location of care is not used: the EHR is shared and the practice's documents sit at several locations) | User allowlist (`ona` CTE in 09, signed off from `EHR_A7`); documents neither owned nor signed by a practice user → excluded | `EHR_A7` (`EHR_A2`, `EHR_A3` informational) |

**Audit queries** (`4_ehr_audit/` = run on ONA0067; `PM_A1` = run on the PM database; `PM_A2` = run on the migration box):

| File | Question it answers |
|---|---|
| `4_ehr_audit/EHR_A0_access_check.sql` | Can the read-only login read the 5 extra tables used (diagnosis master, family history, relationship, document audit trail, merge audit)? |
| `4_ehr_audit/EHR_A1_external_id_spaces.sql` | Which external systems have IDs in this EHR; how many of our patients also belong to another practice's ID space (shared patients)? |
| `4_ehr_audit/EHR_A2_location_allowlist.sql` | Every EHR location of care with our share of its documents (all years) → location → department worksheet (client fills `pm_facility`); no longer decides ownership |
| `4_ehr_audit/EHR_A3_cross_location_patients.sql` | Our patients documented away from their home location / outside the practice; patients by number of locations |
| `4_ehr_audit/EHR_A4_patient_linkage.sql` | Link completeness: PM IDs on 2+ charts, charts with 2+ PM IDs, merged charts, non-patients; **possibly missed patients** (EHR patients with recent notes but no PM link) by location |
| `4_ehr_audit/EHR_A7_document_users.sql` | A: every user who owns or signed documents of our patients, with our share of that user's documents → **document-user allowlist worksheet** (client fills `ours_y_n`). B: our patients by home location (expected ALL / MASS; other rows = patients to move) |
| `4_ehr_audit/EHR_A8_document_file_types.sql` | Document types x note format x status; attached files by file extension; images stored in the database - sizes the document migration |
| `4_ehr_audit/EHR_A9_code_values.sql` | The real values of every code column the extract queries filter on (catches dictionary differences) |
| `4_ehr_audit/EHR_A10_current_rows_allergies.sql` | Current rows only: stop reasons and edit states of problems, medications and allergies; how allergies are coded; names of allergies without an NDC (11 or more patients) |
| `4_ehr_audit/EHR_A11_removed_items.sql` | Whether removed / stopped problems, medications and allergies are reached by the current-row rule, and which stop reason current rows carry on the row before |
| `4_ehr_audit/EHR_A12_appointments.sql` | Future appointments in the EHR by appointment book and location (compare with `2_pm_audit/PM_A4_appointment_results.sql`) |
| `4_ehr_audit/EHR_A5_restricted_and_external_docs.sql` | Restricted / sensitive charts; documents by origin, confidentiality type and external sender |
| `2_pm_audit/PM_A1_facility_scope.sql` | PM database. P1 patients per PM facility (included / obsolete); P2 cross-facility visits (home vs visit facility); P3 every PM facility in use |
| `2_pm_audit/PM_A3_id_spaces.sql` | PM database. N1 every external ID space and how many migrated patients have an ID in it; N2 migrated patients only in other spaces (possibly missed); N3 which spaces. Compare with `EHR_A1` |
| `2_pm_audit/PM_A2_ehr_link.sql` | Migration database. L1 EHR chart link per facility (one / none / 2+); L2 crosswalk orphans, excluded, final extract scope |

**Extraction log (per batch, in the v3 datalogs):** for every segment, rows read = included + excluded (by reason), plus
the batch's PM PatientIds, timestamps and S3 file location — never note text. This is the reconciliation an auditor
asks for, the same way the PM ETL balances source = included + excluded = output.

**Document-user allowlist sign-off** (from `EHR_A7` Query A; these PVIDs go into the `ona` CTE of 09):

| EHR PVID | Login | User name | Job title | Ours (Y/N) |
|---|---|---|---|---|
| | | | | |

## 6. Decisions for the client (sign-off)

| # | Question | Our default in the queries |
|---|---|---|
| D1 | Clinical window | full history, all segments (no date limit) |
| D2 | Inactive problems / stopped medications / inactive allergies | stopped items still on the list: all years. **Removed medications: load as inactive (client 2026-11-26).** **Open for problems and allergies: items REMOVED from the list** (2026-11-25 EHR_A11: 868,960 medications, 87,293 problems incl. 79,626 resolved and 1,227 ruled out, 8,836 allergies) come back inactive with include_flag ASK and are not loaded until decided |
| D3 | Problem code | SNOMED when present, else ICD-10; uncoded → Notesfield PROBLEMLIST |
| D4 | Medication stop reasons / supplies | stop reason kept as EMR code until mapped to athena's list; supplies & equipment → Notesfield MEDICATIONLIST |
| D5 | Food / environmental allergies (no NDC) | Notesfield ALLERGY as text (athena import has no SNOMED allergy code type) |
| D6 | Immunizations | lifetime; given doses structured; refused / not given → Notesfield VACCINELIST; patient-reported kept |
| D7 | Social history items | smoking status, every recorded value; add other items from `06` Query B list |
| D8 | Surgical history without SNOMED code | Notesfield SURGICALHISTORY as text |
| D9 | Document types in "Client to decide" | not loaded until decided |
| D10 | Not migrated as structured data: orders, lab result values (labs arrive as Lab Result documents), flowsheets, review-of-systems / checkbox observations (kept inside the visit notes) | agree |
| D11 | Department for documents | athenaFlow location of care → same department crosswalk as the PM files |
| D12 | Which documents (and ID spaces) belong to this practice in the shared EHR | client feedback 2026-11-24: by user, not by location - a document is migrated when a practice user owns or signed it (A7 allowlist); **open: owner only, signer only, or either** (`practice_owned` shows which matched; the query uses either); patients are registered at the shared ALL / MASS locations (A7 Query B lists exceptions); structured lists (problems, meds, allergies) are chart-wide and migrate whole, with the entering location in `src_entered_location` |
| D13 | Restricted / sensitive charts and confidential documents (A5) | migrate, keep confidentiality type in the trace columns; client confirms |
| D14 | External documents (labs, transcription, outside C-CDA) by sender (A5) | migrate as part of the legal record |
| D15 | Possibly missed patients — EHR patients with recent notes at our locations but no PM link (A4 Query B) | not migrated; client reviews the count and explains |

**Sign-off** — segments 00–10, rules in sections 2 & 4, audit gates in section 5, location allowlist, decisions D1–D15 (with any changes noted):

| Name | Role | Date | Signature |
|---|---|---|---|
| | | | |
