# Oregon Neurology (ONA) - Stage 2 explained in detail (2026-12-08)

Who this is for: anyone (including a new Claude session) who needs to understand Stage 2 end to end - what it moves,
how, what is decided, what is built, what is left. Numbers are from the 100 test patients unless marked otherwise.

---

## 1. Stage 2 in one paragraph

Stage 1 moved the **patients** (from the PM system: demographics, insurance, future appointments). Stage 2 moves those
same patients' **clinical chart** from athenaFlow (the EHR) into athenaOne, using only the **import files athena
accepts** (athena calls them "spec files"). It is a bulk job: we extract once, build one file per spec, athena loads
the files into **athena Preview** (a test copy), the practice checks it, and only then is the final load done. Anything
athena has no file for (visit-level detail: HPI, review of systems, exam) is Stage 3, not Stage 2.

## 2. What Stage 2 covers

| athena file | What it holds | Comes from (athenaFlow) | Our query | Status |
|---|---|---|---|---|
| Problems | problem list (active, inactive, resolved) | PROBLEM | EHR_S01 | built, in client QA |
| Medication | medication list (active, stopped) | MEDICATE | EHR_S02 | built, in client QA |
| Allergies | allergy list | ALLERGY | EHR_S03 | built, in client QA |
| Immunization | vaccines given / reported | IMMUNIZATION | EHR_S04 | built, in client QA |
| Vitals | BP, pulse, weight, height ... | OBS (vital terms) | EHR_S05 | built, in client QA |
| Surgicalhistory | past surgeries | OBS + "S/P" problems | EHR_S08 | built, in client QA |
| Notesfield | everything that has no structured file or cannot load structured (social history, family history, uncoded items) | S01-S08 leftovers | builder | built, in client QA |
| Document | scanned / attached files (PDF, TIF, JPG ...) with an index | DOCUMENT + EXTREFERENCES, files on the NSCIMS01 shares | EHR_S09 (list), EHR_S11 (files) | built for 100 patients, in client QA |
| Document (PM files) | files stored in the PM database (140,607 files, 98.8 GB, mostly TIF) | PM `PatientProfileAttachment` | agent `extract_pm_files` (2.6.0) | built, 20-patient sample not run yet |
| Clientrecordnumber | the patient match key | PM + EHR MRN crosswalk | Stage 1 ETL | done in Stage 1 |
| (not built) Documents written in athenaFlow | visit notes, phone notes, letters stored as text / RTF | DOCDATA | EHR_S10 (designed) | **no client answer - nothing built** |

## 3. How the data flows

```
 Stage 1 patient list (PM, Run 18)
        |
        v
 [1] plan        our PC: split the patients into batches (e.g. 500), keep a ledger (run id)
        |
        v
 [2] send        our PC -> AWS SQS queue -> sync agent on the client PC ONA0067
        |        (agent runs only 19:00-06:00 Oregon time; outside = OUTSIDE_WINDOW, batch stays pending)
        v
 [3] extract     agent runs our read-only queries on athenaFlow (Oracle) / PM (SQL Server),
        |        copies document files from the file shares, writes everything to S3 (PHI, encrypted)
        v
 [4] fetch       our PC downloads the batch results from S3 into C:\Users\lovin\oregon_work\stage2\<run id>
        |        (documents: verify = re-check every file's hash in S3)
        v
 [5] build       our builders apply every rule -> athena spec files + reconciliation + defaults report
        |
        v
 [6] validate    validate_load checks every row against athena's spec (required fields, formats, code lists)
        |
        v
 [7] client QA   test patients + test plan to Sam / Natalie (secure share) ; decisions in the client Excel
        |
        v
 [8] full run    same steps for all patients -> load into athena Preview -> practice validates -> final load
```

Why this shape: the user has **no direct database access** (no SSMS); everything runs through the agent over SQS. The
databases are read-only. Each step can be re-run: a failed batch is retried, a rule change only needs a rebuild (step 5),
not a new extract.

Tools (all in `oregon_sync/tools/`): `clinical_extract_tool` (clinical steps 1-4), `documents_tool` (documents steps
1-6, also PM files), `athena_clinical` (clinical build), `document_review` (review list), `query_pack_tool` (counts-only
reports), query console (GUI: ping, health, run reports, "Update agent").

## 4. Which patients, and how athena finds them

- Patient set = the **Stage 1 PM patients** (PM is the master) that have an athenaFlow chart (EHR MRN crosswalk).
  Patients not in the Stage 1 file are left out (`NOT_IN_PM_LOAD`); rows without an EHR MRN are left out (`NO_EHR_ID`).
- Name, date of birth and sex on every row come from PM, not the EHR (user 12/04).
- athena matches each row to the patient by **Record Number Category 1 = "Legacy EHR ID"** + Client Record Number 1 =
  the EHR MRN - the same key loaded in Stage 1.
- 707 PM patients have no EHR chart (list with Ken) - they get no Stage 2 data.

## 5. Clinical data, area by area

General rule ("raw first, notes as the safety net"): every row is either **loaded structured**, **put in a note**, or
**left out with a reason** - nothing disappears silently. `reconciliation.csv` proves it per area; `defaults.csv`
lists all 48 rules with the rows each one touched and what changes if the practice decides otherwise.

| Area | Rows in | Structured | To notes | Left out | Key rules |
|---|---|---|---|---|---|
| Problems | 1,637 | 1,588 | 41 | 8 | SNOMED code if present, else ICD-10; uncoded -> note; "ruled out / rule out / question of" left out (client); "history of" loads with its status (client); inactive / resolved load as inactive |
| Medications | 2,224 | 1,976 | 243 | 5 | RxNorm, else NDC; uncoded and supplies -> note; stopped / removed load inactive (client); entered in error left out |
| Allergies | 196 | 51 | 145 | 0 | coded (NDC) load; uncoded and removed -> note; "no known drug allergies" -> note (athena cannot import NKDA). **Note-only allergies give no alerts in athena** - the practice must know |
| Immunizations | 844 | 799 | 45 | 0 | CVX / CPT + administered date load (patient-reported too); refused, status unknown, no code, no date -> note |
| Vitals | 6,362 | 6,282 | - | 80 | mapped vital names load; units normalised (lb -> lbs ...); rows failing the spec are left out (no vitals note section) |
| Social history | 3,627 | - | 1,753 | 1,874 | **basics only** (tobacco, alcohol, drugs ... - client 12/02); all into the SOCIALHISTORY note (no athena file) |
| Family history | 151 | - | 151 | 0 | all into the FAMILYHISTORY note (no athena file) |
| Surgical history | 374 | 1 | 319 | 54 | basics only (client 12/03); SNOMED-coded S/P problems load structured, rest -> note |

**How notes work (Notesfield):** athena has fixed note sections (PROBLEMLIST, MEDICATIONLIST, ALLERGY, VACCINELIST,
SOCIALHISTORY, FAMILYHISTORY, SURGICALHISTORY ...). We write **one note per section per patient** (athena appends a
re-imported note instead of replacing it, so it must load once), one dated line per item, newest kept if it passes the
4,000-character limit (10 notes in the 100 patients were cut, marked "[list shortened]"). 295 notes for 100 patients.

**No date window:** full history for every area (client decision 12/02).

## 6. Documents, step by step

### 6.1 Which documents move

A document moves only when **all** of these hold:

1. **It is ONA's:** owned OR signed by a user on ONA's user list (`etl/ref/oregano/ona_user_pvids.csv`). athenaFlow is
   shared with other practices; their documents are never copied, not even to our S3.
2. **Its type migrates** per Natalie's mapping sheet (11/29): e.g. Office Visit -> Encounter Document, Lab Report ->
   Lab Result ... ; not migrated: system / superseded / error types (Clinical Lists Update, Replaced Document,
   Registration Update, Filed in Error) and Preload, ezAccess, WCE, CHADIS, Photographs, unnamed types.
3. **It is signed** (unsigned / on hold / in progress are left out and go on a review list for the practice).
4. **It is not confidential** - confidential documents are held until athena says whether they can load as
   restricted (decision #14).
5. **It has a usable date** (athena refuses future dates; pre-1960 dates load as they are and go on the review list).

Addenda ("Append") cannot be merged into another file without converting it, so each signed addendum moves as its own
document under its main document's category, labelled "Addendum to <type> <date>" (agent 2.5.0).

### 6.2 The files

- Files are copied **as they are** - no conversion (user rule). athena accepts PDF, TIFF, BMP, PNG, JPG, JPEG, GIF, up
  to 50 MB and 175 pages.
- S3 layout: `migration/Oregon/sync/documents/<PM patient ID>/<document ID>_<original name>`; every file has a SHA-256
  hash; `verify` re-checks them all.
- The athena index (`Documents_0001.csv`) has one row per file: patient, date, athenaOne category, internal note
  (type + title; Office Visit adds the visit date), and the `s3://` link athena reads.

### 6.3 Results for the 100 test patients (run docval20261204b, agent 2.5.0)

| Result | Files | Meaning |
|---|---|---|
| In the athena index | 1,295 | copied, verified, format check 0 errors |
| Held (confidential) | 3 | in S3, not in the index until #14 is answered |
| Left out | 4,320 | other practices' documents (most), non-migrating types, unsigned, addenda of non-migrating parents |
| Rejected | 51 | 45 web links (PeaceHealth imaging viewer, partly opened through Internet Explorer), 3 pictures saved on a user's own PC, 3 files missing on the share - with Ken (#6) |

For Sam's 20 test patients: 593 in the index, 1 held, 1,947 left out, 38 rejected - every one listed with its reason
in `document_list_20_test_patients.csv`.

### 6.4 PM files (files stored in the PM database)

- Client: yes, move them (#8). Agent 2.6.0 command `extract_pm_files` reads them one at a time, copies them as they
  are (`.tif` / `.jpg` / `.pdf` added from the PM file type), same checks and same index format.
- Category proposal: "Medical Record Document - Historical Medical Record" (decision #21).
- Sample for the 20 test patients (run `pmfiles20261204`) is planned but **not run yet** (stopped outside the night
  window). Must run before any full PM-files run (#22).

### 6.5 Not built: documents written inside athenaFlow

Visit notes, phone notes and letters are text / RTF inside the database (about 9.98 M signed notes, all practices).
athena cannot import RTF. No client decision on whether / how to convert them -> **nothing is built** (query S10 is only
designed). This is the biggest open scope item of Stage 2 (and it overlaps with Stage 3).

## 7. Decisions

### 7.1 Confirmed (implemented)

- PM is the master for patients; full history, no date window.
- Problems: ruled-out NO; history-of YES with status; inactive as inactive. Medications: removed as inactive.
- All vitals, all immunizations. Social and surgical history: basics only.
- Documents: owner OR signer rule; type mapping (except 4 types); system types out; addenda follow their document;
  unsigned out + review list; PM files move.

### 7.2 Open (client Excel `Oregon\client_reports\Oregon_document_answers_20261204.xlsx`, sheet "Decisions needed")

| # | Question | Our proposal |
|---|---|---|
| 15-17 | Category for External Other, Ancillary Report, PFT; Pharmacy Responses at all? (50 example PDFs on the secure share) | Clinical Document / Imaging-Diagnostic Result; only Neurology's PFT; Pharmacy Responses out |
| 18 | Prior Authorization: approved / denied only in ~45% of titles - title enough? | keep the title |
| 19 | 1 future-dated document | use its creation date |
| 20 | Who receives the unsigned-documents review list | - |
| 21-22 | PM files category; sample before all | Historical Medical Record; 20 then 100 then all |
| 23-29 | Clinical defaults: history window, allergies / immunizations without a code, problem codes, problem list source, visit link | as built (see defaults.csv) |
| 30 | Which document types she sees missing (all 80 are on the sheet) | - |

Waiting on others: Ken - user list sign-off, 707 no-chart patients, #3 expected count, #4 file storage, #6 web links
(recording + MRNs), #7 embedded images; athena - restricted import for confidential documents (#14), Identity Name
and bucket access for the document load; Sam - department / provider crosswalk (received 12/08, **not applied** - user
decision 12/08).

## 8. Deliverables so far (all PHI - secure share only)

| File | What |
|---|---|
| `C:\Users\lovin\oregon_work\Oregon_athena_20_test_patients_20261204.zip` | Sam's 20 patients: test plan, document index + 593 files, full document list, clinical files |
| `C:\Users\lovin\oregon_work\Oregon_athena_100_patients_20261204_v2.zip` | all 100 patients: clinical + documents index + review list + test plan |
| `C:\Users\lovin\oregon_work\stage2\spot_check_20261203\Oregon_20_test_patients_20261204_v2.xlsx` | the test plan (93 rows, Pass / Fail) |
| `C:\Users\lovin\oregon_work\Oregon_document_type_examples_20261204.zip` | 50 example PDFs for Natalie (36 External Other, 14 Ancillary Report) |
| `Oregon\client_reports\Oregon_document_answers_20261204.xlsx` | client workbook (counts only, can be emailed) |
| `Plans/2026-12-04-email-natalie-mapping-answers.md`, `Plans/2026-12-04-message-to-sam.md` | drafts, not sent |

## 9. What is left, in order

| Step | Done when |
|---|---|
| 1. Send Natalie's email + Sam's message (user) | sent, files on the secure share |
| 2. Clarify Ken's items #3, #4, #6, #7 and confidential (#14) | answers in the client Excel |
| 3. Run the PM-files sample (20 patients, night window) | fetched, verified, page counts checked, problem list in the Excel |
| 4. Sam's QA of the 20 patients; Natalie's answers #15-#30 | test plan returned; answers in the Excel |
| 5. Apply answers (rebuild only, no new pull) | new build, validate_load 0 unexpected rejects |
| 6. Decide EHR-written documents (RTF) | client decision recorded |
| 7. Full run, all patients (clinical, documents, PM files) | all batches done, verified, reconciled |
| 8. athena access: Identity Name + read-only bucket access | athena can read our S3 links |
| 9. Load to athena Preview; practice validates | sign-off |
| 10. Final load | after all decisions closed |

## 10. How to run (reference)

```
py -m oregon_sync.tools.clinical_extract_tool plan|send|status|retry|fetch --run-id <id> [--crn <Run18>\clientrecordnumber.csv] [--out <folder>]
py -m oregon_sync.tools.athena_clinical build --in <batch folders> --out <folder> --pm-patients <Run18>\demographicsmatch.csv
py -m oregon_sync.tools.documents_tool plan|send|status|retry|fetch|verify|build|rejects --run-id <id> [--ids-file <csv>] [--pm-files] [--out <folder>]
py -m oregon_sync.tools.document_review --in <S09 batch folders> --out <folder> --pm-patients <Run18>\demographicsmatch.csv [--ids-file <csv>]   (review list, #12 / #13)
py -m oregon_sync.tools.query_pack_tool run --report <Q> --pack <version> --profile slh-oregano-agent   (counts-only reports)
```
AWS profile `slh-oregano-agent` only. Full detail: `Plans/oregon-sync-runbook.md`.

## 11. Rules that always apply

- PHI: never in logs, tests, screenshots or commits; patient-level files only on ONA0067, S3, `oregon_work`, secure
  share - never Drive or plain email.
- Source databases read-only, only through the agent; never bypass the night window; the user publishes agent
  releases and query packs.
- Documents moved as they are; other practices' documents never copied.
- Client questions need evidence and go in the client Excel; emails short (open items only); update existing files in
  place and keep older versions.
- No commits unless asked (nothing committed since 12/03).

## 12. Words used

| Word | Meaning |
|---|---|
| PM / athenaPractice | practice-management system (patients, insurance, appointments) - SQL Server |
| athenaFlow / EHR | the old clinical system (charts, documents) - Oracle, shared with other practices |
| athenaOne / athena Preview | the new system / its test copy where loads are checked first |
| spec file | athena's import file format for one data area |
| sync agent | our program on the client PC ONA0067; takes jobs from SQS, writes results to S3 |
| S01-S11 | our extract queries (S01 problems ... S09 document list, S11 attached files) |
| run id / batch | one extract job and its parts, tracked in a ledger on our PC |
| owner / signer rule | a document is ONA's if an ONA user owns or signed it |
| Notesfield | athena's free-text note sections - our safety net for anything not loadable structured |
