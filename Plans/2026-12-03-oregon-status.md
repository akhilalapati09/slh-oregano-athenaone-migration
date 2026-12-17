# Oregon Neurology migration - status 2026-12-03

Counts only; no patient data. Go-live **1/19/2027** (Ken, 12/03). Next client dates: demographics QA **Fri 12/04**,
appointments / insurance QA **Mon 12/07**, then end-to-end testing (Natalie, 12/02).

---

## 1. What we did

### Agent on the client's RDP box (ONA0067)
- Our sync agent is installed and **pulling data from their systems end to end** (PM database, EHR database, document
  file shares -> encrypted S3). Proven 11/27 (Q5 through the agent = manual Q5, 1,224 / 1,224 rows identical); used for
  every extract since (clinical and documents runs of 12/02-12/03).
- **Self-update from S3** (no RDP needed): 2.0.0 -> 2.1.0 -> 2.1.1 -> 2.1.2 -> 2.2.0 -> 2.3.0, all signed and verified;
  2.3.1 built (installs next). Every version has a detailed changelog.
- Document shares: all 55 `\\server\share` roots the EHR uses ship with the agent; one unreachable share fails only its
  own files.

### Stage 1 - PM (patients, insurance, future appointments)
- Done. Patient / insurance / appointment files built; open residuals are A3, E4, F4 below.
- Appointments: future only, from 1/19/2027.

### Stage 2 - clinical (100-patient validation build, run val20261203)
- 23,299 source rows -> athena files: Problems 1,588, Medication 1,976, Allergies 51, Immunization 799, Vitals 6,282,
  Surgical history 1 structured + 318 in the SURGICALHISTORY note, Notes 295.
- **Natalie's rules (12/02) built:** ruled out -> not migrated (8 in the sample); "history of" -> structured problem with
  its status; inactive problems -> inactive; social history -> basics only; surgical history -> basics only (user 12/03).
- **Design (12/03):** the agent pulls the full raw data; every keep / drop / map rule lives in our ETL builder, so a rule
  change is a rebuild, not a new pull. Exceptions kept at source: sexual / abuse history never pulled; documents use the
  owner / signer rule.

### Documents (100-patient run docval20261203b)
- 5,669 attached-file rows: **1,295 copied to S3 and verified** (size + SHA-256), 4,323 left out by the scope rules,
  51 rejected (48 web links / outside shares, 3 missing files). athena Documents index built (test identity name) -
  validator: 0 rows athena would reject.
- S3 layout: `documents/<Legacy Patient ID>/<EHR Document ID>_<original file name>` - the client's own names (only change:
  `.PDF` -> `.pdf` on 6 files); original path kept in the batch details.
- Files are copied byte for byte (no conversion); the share is only read.
- Files over athena's limits (format, 50 MB, 175 pages) are copied to S3 too and listed in a second index
  (`documents_may_error`) that athena may refuse.
- Client report of rejects with reasons, size, pages and "file in S3" (`rejected_documents.csv`, `rejected_summary.csv`).
- **New (2.3.1):** `external_user_documents.csv` - documents left out because no Neurology user owns or signs them, with
  owner / signer user IDs (never copied); `external_user_owners.csv` - the same counted by account, for Ken's B3 / ESIG.
- **New (2.3.1):** confidential documents are held out of the athena index (files in S3) until the client decides.

---

## 2. What we assumed (our defaults - not confirmed by the client)

| # | Assumption | Effect if wrong |
|---|---|---|
| 1 | **Social history "basics"** = smoking status, tobacco use, oral tobacco, vaping, alcohol use (2 terms), drug use, marital status, occupation | rebuild only |
| 2 | **Surgical history "basics"** = past surgical history, PMH surgery, surgery comment, procedure name, date of surgery + every S/P problem | rebuild only |
| 3 | Symptoms of / hospitalized for / risk of problems -> past medical history note (not structured) | rebuild only |
| 4 | Problems with no code -> PROBLEMLIST note, never active | rebuild only |
| 5 | Unmatched / removed allergies -> ALLERGY note (no drug alerts in athena for these) | rebuild only |
| 6 | Immunizations with status U -> VACCINELIST note | rebuild only |
| 7 | Removed medications -> inactive; entered in error -> left out | rebuild only |
| 8 | No years-back limit: full clinical history migrates | rebuild only |
| 9 | Notes over 4,000 characters are cut (8 in the sample) - athena's Notes limit | rebuild only |
| 10 | Documents: owner OR signer in the 400-user list (inactive users included) | re-pull |
| 11 | **Confidential** = any confidentiality type set (`CONFTYPE <> 0`). That is ~30,774 documents (Behavioral Health 13,472, Confidential 8,437, THRIVE 6,734, Genetic 1,005, Infertility 898, Counseling 145, Women's Health 64, State Exclusion 19) - wider than the "~8k Confidential" quoted in mail | rebuild only |
| 12 | Addenda and system / superseded / error document types are left out | re-pull |
| 13 | Document label: athena Document Label left blank; EHR type + title in Internal Note (Natalie's idea 11/29) | rebuild only |
| 14 | S3 file names keep the client's original names (they contain patient names - treated as PHI, never logged) | re-copy |

---

## 3. What is left (our side)

0. **Decided 12/03 (user):** RTF (B5) -> searchable PDF as recommended in section 5; A3 -> send Ken the PM patient IDs
   only (file ready: `Oregon\client_reports\A3_pm_patients_without_ehr_chart_20261203.csv`, 707 IDs, one column; the user
   uploads it to SFTP); G3 / G5 -> answer drafted in section 6.
1. Install agent **2.3.1** (2.3.0 shipped a draft that would have copied out-of-scope documents - nothing ran on it).
2. Re-run the 100-patient documents pull on 2.3.1 (owner IDs, confidentiality), rebuild index + reports.
3. Send Ken the **owner-account breakdown** of the 4,096 not-owned documents (B3 / ESIG).
4. Switch the document user filter to **Ken's location query** so users added before go-live are included.
5. Build the **manifest for Ken's SFTP files** (`Neurology_EXT`, `PID_SDID_EXTREFID.pdf`) from our EHR extract and load
   them with the same S3 naming (covers most of the 48 web-link rejects).
6. Regenerate the clinical validation checklist for 12/03 and package the 12/03 files (local, PHI).
7. **RTF documents (B5):** recommendation below; build when approved.
8. Department crosswalk for documents (empty today) and the athena **Identity Name** for the Document Link.
9. Delete the 1,295 superseded hash-named files in S3 (needs our OK).
10. Full run (all patients) after the decisions below close; then load to **athena Preview** for ONA's validation.

---

## 4. Waiting for confirmation

### Natalie (Autonomy)
- Confirm the **social / surgical history basics** lists (assumptions 1-2) - she offered 12/02.
- Status of the Clinical Build she asked for **by EOD 12/03**.
- **Confidential documents** (with Kristin): athena imports only a Confidential Chart Alert (4,000 characters, visible to
  permitted users), not the documents. Options: chart alert, manual handling, or leave out. **Which types count?** The
  mails speak of "~8k" (the type named "Confidential", 8,437), but the EHR flags ~30,774 documents with some
  confidentiality type (Behavioral Health 13,472, THRIVE (BH) 6,734, Genetic 1,005, Infertility 898, Counseling 145,
  Women's Health 64, State Exclusion 19). We hold **all** of them out of athena until told otherwise (assumption 11) -
  releasing Behavioral Health as normal documents would expose them to every athena user.
- **Document labels**: more specific labels / Internal Note approach (Sam to follow up).
- Examples of four document types she asked for (Imaging/Diagnostic Result, Clinical Document, Phone Message,
  Prescription - Prior Authorization Request) - Sam.
- RTF approach (below).

### Ken (NSC IT)
- **B3**: are any generic accounts (incl. **ESIG**) owning Neurology documents? We send the owner-account counts.
- **C1**: manifest for the SFTP files - we propose to build it ourselves from the EHR (his question 12/01: "EXTREFID to
  original filename?" - yes, plus document ID, date, type).
- **A3**: 707 patients exist in PM with no matching EHR chart (demographics load: Legacy EHR ID blank). Ken offered
  (12/03) to check whether they are merged charts from **only their PM patient ID numbers**. Approved; ID-only file ready
  for SFTP (section 3, item 0). Then Ken sends demographic updates and we re-link.
- **Agent on ONA0067 (G3 / G5)**: answer drafted in section 6 - the agent is installed and already pulling from their PM,
  EHR and file shares; we ask only for a written OK (G3) and, optionally, an auto-restart setting (G5).
- Ken could not open the workbook link; the tab is **Outcome** (there is no "Decisions Needed" tab) - Sam to resend.

### ONA / Neurology (Kristin, Connie)
- **E4**: future appointments for placeholder "patients" - where should they go in athena? Checked 12/03:
  - Our hold file (no appointment type) has **130** rows, **all placeholders**: NA MEETING 102, NA REMINDER 13, NA 2nd RN
    12, Clinical Trials 3; dates 1/20/2027 - 5/18/2027. No real patient is in it.
  - **4 more placeholder appointments have a type**, so they sit in our ready-to-load file (134 placeholder rows in
    total). We should hold those 4 too until Neurology decides.
  - Ken counts **176** with his query. Likely difference (not yet proven): his query has no status filter (cancelled /
    other statuses included), starts on 1/19 itself and is not limited to the migrated patients. We can run his query
    with a status breakdown to confirm before answering.
- **~5,000 unsigned documents**: providers to sign before cutover (Natalie asked Kristin).
- **D13**: keep SNOMED codes for MIPS / Meaningful Use?
- **C3**: anything in PM that must move to athenaOne?
- **D1-D15** problem / allergy / immunization questions (our defaults above until answered).
- **F4**: 1,540 insurance policies without a member ID.

### athena (Marissa / Imports)
- Identity Name + bucket access for the Document Link (S3).
- Whether RTF text has any import route other than Documents (PDF / images only).

---

## 5. RTF documents (B5) - recommendation

The EHR's own documents (`DOCDATA`: letters, notes typed in the EHR) are stored as **RTF**. athena's Documents import
accepts only PDF, TIFF, BMP, PNG, JPG/JPEG and GIF, so RTF cannot be loaded as it is.

**Recommendation: convert each RTF document to a text-searchable PDF and load it as an athena Document.**
- Clinicians open it in the chart's documents like any scanned document, with the original layout (tables, bold, headers,
  signatures) and text search.
- Same index as the attached files: category from the document type mapping, EHR type + title in Internal Note, the
  clinical date, Legacy Patient ID - so it sits next to the scans of the same visit.
- Conversion on our side only (ETL, after the raw RTF reaches S3) with LibreOffice in headless mode; nothing installed or
  run on the client's box. Each PDF checked against athena's 50 MB / 175-page limits.
- Not recommended: pasting the text into athena Notes - 15 fixed sections, 4,000-character cap, formatting lost, and
  re-imports append.

Before building: count the RTF documents and their sizes (one read-only query), convert ~20 samples, and let
Natalie / Kristin view them in athena Preview.

**Decided 12/03 (user): approved.** Next: the RTF count query (read-only, counts and sizes only) -> ~20 sample PDFs ->
Natalie / Kristin review in athena Preview -> full conversion in the ETL.

---

## 6. Draft answer to Ken - G3 / G5 (agent on ONA0067)

> Hi Ken,
>
> Thanks for the G5 guidance. Quick update on our agent on ONA0067:
>
> - The SmartLink agent is installed on ONA0067 and has been pulling data from your PM database, the EHR database and the
>   document file shares since 11/27. It only reads (it never writes to your systems) and sends the results encrypted to our S3. Updates install themselves from our signed releases, so nobody needs to
>   log in to ONA0067 for them.
> - **G3:** could you confirm in writing that the agent may stay on ONA0067 through go-live (1/19/2027) and the
>   post-go-live window?
> - **G5:** today it runs as a scheduled task under the account it was installed with. It keeps running when the RDP
>   session is closed, but it stops if that account is signed out or the server restarts (for example after Windows
>   updates), until someone signs in again. Nothing else is needed from your side for it to work. If NSCIT can spare a few
>   minutes, the one change that would make it restart on its own is to set the existing task "Oregon Sync Agent" to
>   **"Run whether user is logged on or not"**, under an account that can
>   read the PM / EHR databases and the document shares. SYSTEM would not work, as it has no access to the shares or the
>   PM login. If you prefer to leave it as it is, we will check the agent after each patch weekend.
>
> Thanks,

---

## 7. 100-patient documents run on agent 2.3.2 (docval20261203c, 12/03)

- 5,669 document rows: 1,295 uploaded (all verified in S3), 4,323 left out by rule, 51 rejected, 0 failed.
- athena index: 1,292 delivered, **3 confidential held**, may-error index 0; validator: 0 rows athena would reject.
- Left out by rule: 4,096 not owned / signed by a practice user (206 owner accounts; the top account alone 784 documents
  on 6 patients, the next 428 on 27), 186 system / superseded / error types, 34 addenda, 7 unsigned.
- Rejected: 48 FILE_REF_NOT_SUPPORTED (external / link references - Ken's C1 SFTP files), 3 FILE_MISSING.
- Files: `C:\Users\lovin\oregon_work\stage2\docval20261203c\` (`client_report\external_user_owners.csv` = PVIDs + counts,
  no patient data - ready for Ken's B3 / ESIG review).

---

## 8. EHR spot check of the 100-patient pull (user, 12/03)

- Workbook (PHI, local): `C:\Users\lovin\oregon_work\stage2\spot_check_20261203\EHR_spot_check_100_patients_20261203.xlsx`
  (15 test cases, 106 random picks). User: "what I noticed are all looking good".
- Identity 9 / 10 pass. 1 sex mismatch: the EHR record holds U, PM holds F (athena demographics use PM) -> fix: the
  clinical files take sex from PM.
- Medication and problem count differences are explained by our rules (discontinued history kept; S/P problem moved to
  surgical history).
- **Gap found:** EHR-written documents (visit notes, phone notes, letters, results - S09 / S10, RTF) are not pulled yet.
  Only attached / scanned files are (about 54 of 61 and 597 of 650 documents missing in two charts). Next: add S09 to the
  agent, run per-patient counts for the 100, then RTF -> PDF samples.

---

## 9. Sam 12/03 evening - clinical answers and open items

- Client answers (via Sam): ruled out -> NO; history of -> YES as ACTIVE; inactive -> YES as inactive; social history ->
  YES, basics. Our build matches, with one question: a "history of" problem that was stopped in the EHR loads as
  inactive today (PRB_HISTORY_OF_STRUCTURED: "active unless inactive / resolved"). Confirm: force active, or keep the stop?
- Sam offers help defining social history basics -> send him assumption 1 (and surgical, assumption 2) to confirm.
- **Not yet in any decision list (added now):**
  - EHR-written documents (visit notes, phone notes, letters, results; S09 / S10) are not pulled yet. The RTF -> PDF
    decision (B5) covers their format, not the pull. Needed for the Clinical Build sign-off: per-patient counts for the
    100, then PDF samples.
  - D9 document types still "client to decide": Preload, Handout, CHADIS, WCE, Research Visit, Photographs, ezAccess.
- "Decisions Needed" tab: the tab is "Outcome"; Ken could not open the link - Sam to resend.

## 10. 12/04 - client mapping answers applied, PM reports over SQS, open-question answers

- **Agent 2.4.0** (2.3.3 built, never published; 2.4.0 includes it). Health: RUNNING 2.4.0.
  - Document type mapping per Natalie's 11/29 sheet in S09 / S11 (new category SKIP = client says not migrated; ASK
    removed). Office Visit note = 'Office Visit MM/DD/YYYY - <summary>'.
  - PM report queries over SQS (`7_pm_reports/P*`, pack source pm) - the user has no SSMS; everything runs via the agent.
- **Query packs**: 20261204.1 (early build, published by mistake - do not use), 20261204.2 (Q8-Q10, P1),
  **20261204.3** (adds P2) - current.
- **100-patient documents run on 2.4.0** (docval20261204): 5,669 rows, 1,295 files verified in S3, athena rejects 0.
  Index categories: Admin 181 (new: Internal Other 130 + Prior Auth 51), Admin - Signed Forms 115 -> 1, Clinical
  Document 235 -> 220, Phone Message 82 -> 81, Prior Auth Request 51 -> 0. 60 documents SKIP by client decision
  (CHADIS 39, Preload 12, WCE 9). Delivered 1,292, unchanged.
- **Q8 (#12 undated)**: no undated documents; 134 before 1960, 2 future; all have a created date.
- **Q9 (#13 unsigned)**: 5,040 (ONA home location 2,317; 'All' 1,433; other practices ~1,290). Patient list =
  `6_client_review/R1` (practice runs it on ONA0067).
- **Q10 (4 'need examples' types)**: External Other = intake forms; Pharmacy Responses = 59,953 eRx replies, no files;
  Ancillary Report = EEG / monitors / oximetry; PFT = spirometry / full PFT.
- **PM files (#8, P1/P2)**: dbo.PatientProfileAttachment, 140,607 files, 98.8 GB, 59,920 patients, TIF 129,959; no
  report type on any file; none > 50 MB; 14 msg / html not importable. Extract not built (new agent command + category
  decision + duplicate check on 100 patients first).
- **Email to Natalie drafted**: `Plans/2026-12-04-email-natalie-mapping-answers.md` (4 questions: categories for the
  example types, Pharmacy Responses yes/no, future dates -> created date, PM files category).
- **Open on our side**: S09/S10 EHR-written documents not pulled; sex from PM in clinical files; Ken's homelocation
  query for the user list; E4 176 vs 134; flaky test test_query_console_core::test_result_files_newest_first (mtime tie).
- **PM is the master for patients (user 12/04)**: `athena_clinical build` now requires `--pm-patients` (Stage 1
  demographicsmatch, Run18); name / middle name / DOB / sex come from PM; patients outside the PM load are excluded
  (NOT_IN_PM_LOAD). 100-patient rebuild `stage2/val20261204_pm`: row counts unchanged, 0 NOT_IN_PM_LOAD; PM differs from
  the EHR for 2 patients' sex, 2 last names, 1 DOB; middle name filled for ~57. The 20-patient zip sent to Sam is from the
  12/03 build (EHR demographics) - rebuild it before Sam's QA relies on name / sex.
