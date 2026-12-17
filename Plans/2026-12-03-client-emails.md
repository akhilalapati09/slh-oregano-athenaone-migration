# Client email - 12/03 (draft, not sent)

**To:** Ken, Natalie
**Cc:** Kristin, Sam
**Attachments:**
- `Oregon\client_reports\Oregon_confirmations_20261203.xlsx`
- `Oregon\client_reports\A3_pm_patients_without_ehr_chart_20261203.csv` (707 PM patient IDs; send as secure / encrypted email)

**Subject:** Oregon Neurology migration - status 12/03 and confirmations needed

---

Hi Ken, Natalie,

Below is where we are on the migration, what we have assumed, what is next, and the confirmations we need from each of
you. The attached workbook has one row per question with an Answer column (sheet "Confirmations"), plus the counts behind
each question. It holds counts, user IDs and placeholder appointments only, no patient details. The second attachment is the A3 list of
PM patient ID numbers (IDs only, no names or dates).

**Where we are**

Agent on ONA0067
- Our SmartLink agent has been installed on ONA0067 since 11/27 and pulls data from your PM database, the EHR database and
  the document file shares. It only reads; it never writes to your systems. Results go encrypted to our storage, and the
  agent updates itself from our signed releases, so nobody needs to log in for updates.
- Every extract since 11/27 has run through the agent. Our first check matched a manual query row for row.

Stage 1 - PM (patients, insurance, future appointments)
- Patient, insurance and future appointment files are built (appointments from 1/19/2027 on). Demographics QA is set for
  Fri 12/04 and appointments / insurance QA for Mon 12/07.
- Open items: the 707 PM patients with no EHR chart (A3), placeholder appointments (E4) and policies without a member ID
  (F4), all below.

Stage 2 - Clinical (100-patient validation build)
- Built for problems, medications, allergies, immunizations, vitals, surgical history and notes.
- Natalie's rules from 12/02 are applied: ruled-out problems are not migrated, "history of" problems load with their
  status, inactive problems load as inactive, and social and surgical history are limited to the basics.
- Every keep / drop / mapping rule sits in our build step, not in the data pull. A rule change is a quick rebuild, not a
  new pull from your systems.

Documents (100-patient test)
- 5,669 attached documents for the 100 test patients:
  - 1,295 copied byte for byte and verified;
  - 4,323 left out by the agreed rules;
  - 48 point to external or web links;
  - 3 files are missing on the share.
- The athena document index built from it passes athena's format checks with no errors.
- Files keep your own folder and file names (patient ID, then document ID and the original file name).
- 3 confidential documents in the sample are held back until the confidential question below is answered.
- The EHR's own typed documents are stored as RTF, which athena's document import does not accept. We will convert them to
  text-searchable PDFs on our side, so they open in the chart like any scanned document with their layout and text
  search. Nothing runs on your server for this. We will send about 20 samples to review in athena Preview before
  converting the rest.

**What we have assumed**

Until you confirm otherwise, we build with the defaults listed in the "Assumptions" sheet (13 items). The main ones:
- Social history basics are smoking status, tobacco use, oral tobacco, vaping, alcohol use, drug use, marital status and
  occupation.
- Surgical history basics are past surgical history, PMH surgery, surgery comment, procedure name, date of surgery and every
  "S/P" problem.
- No years-back limit: the full clinical history migrates.
- Notes longer than 4,000 characters are cut at athena's limit (8 in the sample).
- A document migrates when its owner or its signer is a Neurology user.
- Addenda and system / superseded / error document types are left out.
- The athena Document Label stays blank, and the EHR document type and title go in the Internal Note.

A change to any of these is a rebuild on our side. Natalie, could you confirm or correct them, the social and surgical
history lists first?

**What is next on our side**
- Switch our document user filter to Ken's usr.homelocation query, so users added before go-live are included, and send
  the new counts.
- Count the RTF documents and send the PDF samples.
- Load the files Ken places on SFTP (Neurology_EXT) under the same naming.
- Once the questions below are closed: the full run for all patients, then the load to athena Preview for your validation.

**Confirmations needed**

Ken
1. Document owners (B3 / ESIG): for the 100 test patients, 4,096 documents were left out because no Neurology user owns or
   signed them. They come from 206 user accounts, and two accounts alone own 784 and 428 of them, so we think some
   Neurology or generic accounts (for example ESIG) are missing from our list. Could you mark each account in the sheet
   "B3 Document owners"?
2. PM patients with no EHR chart (A3): as you offered, the PM patient ID numbers of the 707 patients are attached
   (A3_pm_patients_without_ehr_chart_20261203.csv, IDs only). Please let us know which are merged charts, and send any
   demographic updates.
3. Agent on ONA0067 (G3): could you confirm in writing that the agent may stay on ONA0067 through go-live (1/19/2027) and
   the post-go-live period?
4. Agent restart (G5, optional): nothing is needed from your side for the agent to work. It runs as a scheduled task under
   the account it was installed with and keeps running when the RDP session is closed. It stops only when that account
   signs out or the server restarts, until someone signs in again. If NSCIT can spare a few minutes, setting the existing
   task "Oregon Sync Agent" to "Run whether user is logged on or not" would let it restart on its own. The account needs
   read access to the PM and EHR databases and the document shares; SYSTEM would not work, as it has no access to the
   shares or the PM login. If you prefer to leave it, we will check the agent after each patch weekend.
5. External files (C1): yes, a list of EXTREFID to file name for the Neurology_EXT files would help. With the
   PID_SDID_EXTREFID.pdf naming we can match them without it, so the list is a cross-check. In the 100-patient test,
   48 documents point to external or web links, so these files matter.

Natalie (with Kristin)
6. Confidential documents: athena imports only a Confidential Chart Alert, not the confidential documents themselves. The
   mails mention about 8k, which matches the type named "Confidential" (8,437 documents). The EHR, however, marks about
   30,774 documents with some confidentiality type:
   - Behavioral Health 13,472
   - Confidential 8,437
   - THRIVE (BH) 6,734
   - Genetic 1,005
   - Infertility 898
   - Counseling 145
   - Women's Health 64
   - State Exclusion 19

   Which types should stay confidential (held out, or a chart alert), and which can load as normal documents? Until we
   hear back we hold all of them, because loading Behavioral Health as normal documents would make it visible to every
   athena user. The sheets "Confidential by type" and "Confidential detail" have the breakdown by document type.
7. Assumptions: please confirm or correct the "Assumptions" sheet.
8. Clinical Build: what is the status of the final Clinical Build you asked for by end of day 12/03?
9. Document labels: is it OK to leave the athena Document Label blank and put the EHR document type and title in the
   Internal Note?

Neurology (through Natalie / Kristin)
10. Placeholder appointments (E4): 134 future appointments (1/20/2027 - 5/18/2027) are booked on placeholder records, not
    real patients:
    - NA MEETING 102, NA REMINDER 13, NA 2nd RN 12 and Clinical Trials 3 have no appointment type;
    - 4 more Clinical Trials appointments have the type "Clinical Trial".

    We are holding all of them. Should they be loaded, dropped, or recreated in athena as blocks or reminders? The full
    list is in the sheet "E4 Placeholder appointments". Ken counts 176 with his query; we are checking the difference and
    will confirm.
11. Unsigned documents: when do you expect the ~5k unsigned documents to be signed? We will run the final document pull
    after that, so they are included.
12. D13: should SNOMED codes be kept for MIPS / Meaningful Use?
13. C3: is there anything in PM that must move to athenaOne?
14. F4: 1,540 insurance policies have no member ID. Should we load them as they are, or will the practice update them
    first?

Thanks, and happy to walk through any of this on a call.

[Your name]
