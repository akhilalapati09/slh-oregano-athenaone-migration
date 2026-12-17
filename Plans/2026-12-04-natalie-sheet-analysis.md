# Natalie's mapping sheet - what she said, what it means, status, our suggestion (read 12/04 from the live sheet)

Source: Google Sheet "Copy of Oregon_document_type_mapping_for_confirmation_20261129.xlsx" (tabs Decisions needed + Type
mapping), read verbatim 12/04 evening. Read-only; nothing written to the sheet.

## A. Decisions tab

| # | Her answer (verbatim, short) | Status | Next / suggestion |
|---|---|---|---|
| 1 | NEED KEN INPUT (which users are the practice's) | Open - Ken | Ken gave the home-location query (12/02); switch our user list to it; ask Ken about generic accounts (ESIG) - already asked 12/03 |
| 2 | "Anything owned or signed by the practice ... (Ken please confirm)" | Applied (owner OR signer) | Ken to confirm |
| 3 | NEED KEN INPUT (expected count) | Open - Ken | - |
| 4 | NEED KEN INPUT (where files are) | Answered by our access test (NSCIMS01 shares readable from ONA0067) | Tell Ken: no action needed unless other shares exist |
| 5 | NEED KEN INPUT (export vs direct read) | Done: agent reads the shares read-only | Tell Ken: no export needed |
| 6 | NEED KEN INPUT (159,265 web links) | Open - not handled today (links are not files) | Suggest: keep the link text in the Internal Note, file not migrated; Ken to say if PeaceHealth / ezAccess can export |
| 7 | NEED KEN INPUT (32k images in the DB) | Open - Ken | - |
| 8 | "Yes, please move files currently held in the athenaPractice (PM) database" | Approved; sized (140,607 files, 98.8 GB, TIF/JPG/PDF) | BUILD: agent command to copy them AS THEY ARE; samples for Sam's 20 test patients; category = our proposal until #21 |
| 9 | "See Type Mapping tab" | Applied (agent 2.4.0) | - |
| 10 | "Yes, agree that these are not needed" | Applied | - |
| 11 | "Yes, that would be ideal" (addenda added to their note) | GAP: 18,859 addenda carry a FILE (PDF). Today they are excluded with "added to parent", but a file cannot be added to another file without converting | Suggest: load each addendum file as its own document, same category as its parent, Internal Note "Addendum to <parent type> <date>"; 34 such files in the 100 test patients |
| 12 | "Full history. Is there one certain document type that doesn't have dates associated? ... wondering if it's a specific subset" | Answered with evidence (Q8): NO document is undated. 136 have an unusable date: 134 before 1960, 2 in the future. Not one subset - spread over scanned types; 52 of them are in types that do not migrate anyway (Filed in Error 38, Clinical Lists Update 12, Append 2) | Tell her: no undated subset; the ~84 that would migrate (mostly Signed Consents 30, Outside Medical Records 18) go on the review list; future dates -> created date (#19) |
| 13 | "Yes leave out and please export a list for review." | Left out. List: tool built (document_review.py); blocked by the S09 pull failing on the agent | Fix S09 (agent returns the error code), then the list: 20 test patients -> all. Her sheet says 5,162 unsigned, our count 5,040 (12/04, signed status changes daily) - say so |
| 14 | "Yes, these need to be migrated but let me check with athena team ... sensitive/restricted" | Held out of the index until athena answers (athena 11/30: chart alert marked Confidential; Sam asked if it covers the documents - no answer) | Wait for athena |

## B. Type mapping tab - her comments

| Type | Her comment | Status | Next / suggestion |
|---|---|---|---|
| Preload, ezAccess, WCE, CHADIS, Photographs, type 32, type 0 | Do not need to move | Applied (SKIP) | - |
| Handout, Research Visit | Clinical Document | Applied | - |
| Office Visit | "visit type & date of visit in 'Internal Note' ... searchable" | Date added; visit type = document title (SUMMARY) - NOT yet proven that the title holds the visit type | Verify with a counts-only titles report (top Office Visit titles); if titles are not visit types, suggest the PM appointment type of that date |
| Internal Other | Admin | Applied | - |
| Internal Correspondence, External Correspondence, Rx Refill, Medical Letters | Clinical Document | Applied | - |
| Imaging Report | "specific imaging type in the Internal Note where possible" | Title already in the note; NOT yet proven that titles name the imaging type | Verify with the same titles report |
| External Other, Pharmacy Responses, Ancillary Report, PFT | NEED EXAMPLES | Examples found (Q10) | Our proposals in the 12/04 workbook #15-#17 |
| Prior Authorization | Admin; "LABEL INSURANCE APPROVAL / DENIAL AND IDEALLY THE MEDICATION" | Admin applied, title in the note; approval / denial has no field | Verify with the titles report how often the title holds the medication / approved / denied; suggest accordingly |
| Clinic Consult | Encounter Document - Progress Note | Applied | - |
| Omnibus | Admin - Consent, "We need this document migrated" | Applied | - |

## C. To complete before we answer her
1. Titles report (counts only, titles used on 11+ documents) for Office Visit, Imaging Report, Prior Authorization -
   proves or corrects items B (needs a query pack; you publish).
2. Addenda with files (#11): decide our suggestion (above) and apply it.
3. S09 fix -> review list (#12 / #13).
4. PM files (#8): copy command + 20-patient samples.
5. Then update the 12/04 workbook ("Decisions needed" + answers) and send - decisions in the Excel only.
