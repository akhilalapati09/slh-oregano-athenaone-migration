# Email to Natalie - 12/04 (draft, not sent)

**To:** Natalie
**Cc:** Kristin, Sam, Ken

**Files**
1. Attach: `Oregon\client_reports\Oregon_document_answers_20261204.xlsx` (counts only, no patient data - normal email is
   fine).
2. Secure share only (real patient documents - never as an email attachment or on Drive):
   `C:\Users\lovin\oregon_work\Oregon_document_type_examples_20261204.zip`

**Subject:** Oregon migration - your document answers are in; examples and a few open items

---

Hi Natalie,

Thank you for the document mapping sheet. All your answers are implemented and tested on our 100 test patients.

Your questions:

- Documents without a date (#12): every document in athenaFlow has a date, so no type is undated. We use the document's
  clinical date, the one your staff see on the chart. 136 documents have a date athena cannot use as it is - 134 before
  1960 and 2 in the future - spread over 21 types, mostly what looks like a mistyped year on a scan. Of those that would
  move, 82 old-dated ones load with their date and are on the review list, and the 1 future-dated one waits for your
  answer on #19. We never change a date without your OK. Details: sheet "Undated documents (#12)".
- Examples for the four types you were not sure about: we put real examples on the secure share
  (Oregon_document_type_examples_20261204.zip) - 50 documents from our test patients as PDFs: 36 External Other (29
  patients, 2012-2026) and 14 Ancillary Report (every one in our test patients that would move), with an index listing
  each document's type, title, date, MRN and athenaFlow document ID, the category we propose, and a column for your
  comment.
  - PFT (pulmonary function tests) and Pharmacy Responses (pharmacy replies to e-prescriptions, no file): none of these
    in our test patients was owned or signed by a Neurology user, so they look like other practices' documents and
    would not move under your rule (#2). If the full run finds any that are yours, we will send examples then.
- Document types missing from the sheet: the mapping sheet lists all 80 types that have documents on Neurology
  patients, and none of our 100 test patients has a document outside them. Please name the types you expected in #30 and
  we will check each one.

What we still need from you is in the attached workbook, sheet "Decisions needed" (#15 to #30). Each question has our
proposal; "agree" in the yellow column is enough where it works for you. In short:

1. The four types above: which athenaOne category, after you have seen the examples (#15 to #17).
2. Prior Authorization: approved / denied appears in only about 45% of the titles, and athenaFlow has no separate field
   for it. Is the title in the note enough? (#18)
3. The one document with a future date: may we use the date it was created? (#19)
4. Unsigned documents: who should receive the review list? It holds patient details, so it goes through the secure
   share. (#20)
5. Files stored in the PM system: the athenaOne category, and testing on a sample before moving all of them (#21, #22).
6. Clinical: history window, allergies and immunizations without a code, problem codes and problem list source,
   visit link (#23 to #29).
7. The document types you see missing from the sheet (#30).

Still open elsewhere:
- Confidential documents: we are holding them out until you hear from athena about restricted import.
- 51 files in the 100 test patients could not be included (48 web links, 3 missing on the file share): with Ken.

Happy to walk through it on a call if that is easier.

Thanks,

[Your name]
