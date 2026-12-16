# Email to Sam - 12/04 (draft, not sent)

**To:** Sam
**Cc:** Naveen
**Subject:** Oregon migration - updated athena files for your QA + status and open decisions

**Attachments / files**
1. `Oregon\client_reports\Oregon_document_answers_20261204.xlsx` - counts only, no patient data: attach to the email.
2. `C:\Users\lovin\oregon_work\Oregon_athena_100_patients_20261204_v2.zip` - PATIENT DATA: secure share / SFTP only, never as
   an email attachment or on Drive. Replaces the 12/03 zip.
3. `C:\Users\lovin\oregon_work\Oregon_athena_20_test_patients_20261204.zip` (116 MB) - PATIENT DATA, secure share only. The
   20 test patients on their own: test plan, documents index plus the 593 files themselves, a list of all 2,579 source
   documents with what happened to each, and the clinical files.

---

Hi Sam,

Here are the updated files you asked for, plus where we are.

1. athena files for your QA (on the secure share: Oregon_athena_100_patients_20261204_v2.zip)
- Oregon_20_test_patients_20261204_v2.xlsx: the test plan. Same 20 test patients as yesterday, one row per patient and test
  case (common, medium and edge cases), with Pass / Fail and Comment columns. Start with its "Read me" sheet.
- clinical (CSV, athena clinical import format): Problems, Medication, Allergies, Immunization, Vitals, Surgical history
  and Notes for all 100 patients, plus the same files cut down to the 20 test patients. defaults.csv lists every rule we
  applied and how many rows it touched.
- documents (CSV, athena document index format): the index for all 100 patients, plus exceptions.csv with every document
  left out and why.
- review: the documents that need the practice's attention (unsigned, on hold, or a date athena cannot take) - 1 in the
  100 patients, none in your 20.

For your 20 test patients there is also a separate package (Oregon_athena_20_test_patients_20261204.zip, secure share):
- the test plan workbook;
- the documents index plus the 593 files themselves, so you can open each one;
- document_list_20_test_patients.csv: every source document of the 20 patients (2,579), and whether it is in the index,
  held out, not moved or rejected, with the reason. Use it to reconcile against athenaFlow;
- their clinical files.

Changed since yesterday's files: patient name, date of birth and sex now come from PM (PM is the master for patients),
and Natalie's document type answers are applied. Addendum files now move as their own documents under their main
document's category, labelled "Addendum to <type> <date>". The clinical rows themselves are unchanged, so anything you have
already checked still holds.

2. Status and decisions (attached: Oregon_document_answers_20261204.xlsx)
- "Project status": everything confirmed, done, and waiting, with who it is waiting on.
- "Decisions needed": the open questions for Natalie with our proposal, and a yellow column for her answers. I am sending
  her the same workbook.
- The other sheets hold the counts behind the answers to her mapping sheet questions.

The one item on your side: the Department ID and Provider ID crosswalk from athena.

Next from us: the documents written in athenaFlow (visit notes, phone notes, letters) as searchable PDFs, with samples
for review. Any QA findings we turn around as a rebuild, no new data pull needed.

Thanks,

[Your name]
