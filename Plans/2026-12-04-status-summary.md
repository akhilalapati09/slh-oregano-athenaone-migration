# Oregon migration - one-page status (12/04/2026)

## 1. Confirmed by the client

Patients / PM (Stage 1)
- PM is the master for patients, insurance and appointments (our rule, user 12/04).
- Future appointments from go-live 1/19/2027 on.

Clinical (Natalie, 12/02-12/04 via Sam)
- Ruled-out problems: not migrated.
- "History of" problems: migrated with their status.
- Inactive problems: migrated as inactive.
- Removed medications: migrated as inactive.
- All vitals and all immunizations migrate.
- Social history and surgical history: basics only (Natalie agreed 12/04).

Documents (Natalie, 11/29 mapping sheet)
- Document type mapping: every type decided, except 4 she wanted examples for.
- A document is ours when a Neurology user owns OR signed it (Ken to confirm the user list).
- System / superseded / error types are left out; addenda are merged into their note.
- Full history (no date limit).
- Unsigned documents: left out, and a list sent for review.
- Confidential documents: migrate - but Natalie is checking with athena whether they can load as restricted.
- Files stored in the PM system: yes, move them.

## 2. Waiting for the client

Natalie (workbook Oregon_document_answers_20261204.xlsx, sheet "Decisions needed", #15-#29 - not sent yet)
- The 4 document types (External Other, Ancillary Report, PFT, Pharmacy Responses) and the Prior Authorization note.
- Future-dated documents -> creation date.
- Who reviews the unsigned-documents list.
- PM files: one category for all, and a 100-patient test first.
- Clinical defaults: history window (full vs 5 years), allergies without a code, removed allergies, immunizations with
  status unknown, SNOMED vs ICD-10, problem list source, no visit link.
- Confidential documents: athena's answer on restricted import.

Ken
- The user list: which accounts are Neurology's, incl. generic accounts (ESIG, histimp) - B3.
- The 707 PM patients without an EHR chart (list sent 12/03) - merged charts / updates.
- Rough expected document count (#3); images stored inside athenaFlow, 32k / 9.7 GB (#7).
- Written OK for the agent on ONA0067 through go-live (G3); optional auto-restart (G5).

Sam / athena
- Department ID and Provider ID crosswalk (blocks the provider files and final mapping).
- athena: Identity Name and S3 bucket access for the document load; PM vs EHR ID as primary (F3).

Neurology / other
- Placeholder appointments (E4, 134 - Ken counts 176): load, drop or recreate?
- 1,540 insurance policies without a member ID (F4).
- Cutover date for the final appointment file (E2 - "closer to go-live").
- QA: demographics Fri 12/04, appointments / insurance Mon 12/07; Sam's QA of the 20 test patients.

## 3. Completed on our side

- Stage 1 PM files built: patients, insurance, appointments (Run18).
- Agent on ONA0067: running 2.4.0, self-updates from signed releases; runs EHR and PM queries over SQS.
- Clinical: 100-patient build with every confirmed rule, PM demographics; 20 test patients + test plan zipped for Sam
  (Oregon_athena_100_patients_20261204.zip).
- Documents: 100-patient run on 2.4.0 - 1,295 files in S3, all verified; athena format check 0 errors; Natalie's mapping
  applied; owner/signer rule at source; confidential documents held.
- Answers to Natalie's sheet questions: no undated documents; 5,040 unsigned; what the 4 types are; PM files sized
  (140,607 files, 98.8 GB).
- EHR spot check of the 100 patients (you): all good.
- Drafts ready: email to Natalie + workbook; message to Sam + zip.

## 4. Still remaining on our side

To send now (you)
- Email to Natalie with the workbook; then the message to Sam with the zip (secure share, PHI).

To build
- EHR-written documents (visit notes, phone notes, letters - RTF): add to the agent's pull, count, convert samples to PDF
  for review. Biggest open piece.
- Unsigned-documents list by patient (needs the same pull) - once #20 is answered.
- PM files extract (new agent command) - after #21 / #22.
- Document user list from Ken's home-location query - after Ken (B3).
- E4: run Ken's 176 query and explain the difference to our 134; move 4 Clinical Trial appointments to the hold file.

After the answers / QA
- Apply #15-#29 answers (rebuild, no new pull).
- Full run, all patients (clinical + documents), then the load into athena Preview for their validation.

Housekeeping
- Nothing is committed to git yet (all App changes since 12/03 are local).
- Old S3 test objects (1,295 hash-named files) to delete once you OK it.

## Update 12/04 evening
- EHR RTF documents: NO client clarity yet (our 12/03 question to Sam unanswered; Natalie's sheet silent). Nothing built;
  the pure-Python converter written today was removed again (user: no RTF to convert -> nothing to do).
- PM documents (#8, Natalie: yes move them): TIF / JPG / PDF / PNG - moved AS THEY ARE, no conversion. Plan: agent 2.5.0
  command extract_pm_files (same part columns as S11 -> documents_tool verify / build / rejects reused), samples = Sam's
  20 test patients + Natalie approval; category proposed in decision #21.
- Review manifest (#12 / #13): tool oregon_sync/tools/document_review.py built + tested; clinical_extract_tool accepts
  --segments S09. S09 run docidx20261204 (100 patients) FAILED QUERY_FAILED on the agent - error text not returned;
  2.5.0 adds the error code to failed-extract results to diagnose.
