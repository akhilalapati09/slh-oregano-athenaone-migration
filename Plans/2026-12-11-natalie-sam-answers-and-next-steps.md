# Oregon - Natalie's answers (sheet + GChat), Sam's problem-list suggestion, next steps (12/11/2026)

Sources: Natalie's copy of `Oregon_document_answers_20261204.xlsx` on Drive (Decisions needed #15-#30), her email of 12/11, her
GChat confirmations of 12/11 (relayed by the user), Sam's problem-list suggestion (GChat, with a screenshot of one test patient).
Counts only. Numbers: T0 raw extract (clinT0_20261209) and the Stage 1 PM encounter history (Run 18).

## 1. Demographics (Stage 1)

| Item | What we did | Natalie | Next step |
|---|---|---|---|
| Preferred Name repeats First Name | Fixed in code 12/10 (blank when equal; 80,945 rows); file not regenerated | Reported; "already on top of this" | Regenerate with the two items below - one new file |
| Patient notes | We filled athena Notes from PM `PatientProfile.ProfileNotes` (the **Patient Notes** box, left on PM's Additional tab) | Use the **Patient Alert Notes** box (right) instead | Find its PM column (schema report via the agent - not in our mapping yet), count filled rows, switch `PM_E01` |
| Home phone | Home -> Home Phone | Home phone -> athena **mobile/cell**, the others -> home or other | **Waiting:** only when the cell field is blank? Build once she confirms |

## 2. Documents

| # | Item | What we did | Natalie | Next step |
|---|---|---|---|---|
| 14 | Confidential documents | Held out (6,511: Confidential 5,614 + Genetic 896) | **Bring them into athena** (GChat) | Include them. Confirm with her: Genetic too? Any marking in athena (Natalie said staff may mark them confidential after load) |
| 6 | Web links | Left out (25,032 on ONA documents) | Doesn't think they move; confirming one last time with the clinic | Keep out; close when she confirms |
| 15 | External Other | Clinical Document built | Agreed incl. 'Friends and Family Release' -> Admin - HIPAA/Privacy | **Build** the Friends and Family Release rule (title-based) |
| 16 | Ancillary Report, PFT | Imaging/Diagnostic Result; owner/signer rule | Agreed | none |
| 17 | Pharmacy Responses | Proposed "leave out", but the query maps them to Phone Message | Agreed: leave out | **Fix:** move to the not-migrated list (S09 / S11 / S12) |
| 18 | Prior Authorization | Title in Internal Note | Agreed | none |
| 19 | 1 future-dated document | Creation date | Agreed | verify in the builder |
| 20 | Unsigned review list | To Kristin, secure share | Agreed | user sends after the next document build |
| 21-22 | PM files | Historical Medical Record; 20 -> 100 -> all | Agreed | run the 20-patient sample |
| 30 | Missing types | all 80 on the sheet | can't remember | close |

## 3. Clinical (Stage 2)

| # | Item | Built now | Natalie | Next step |
|---|---|---|---|---|
| 23 | History | full | full; **5 years only for encounter recreation** | Stage 3 rule |
| 24 | Uncoded allergies | ALLERGY note | agreed | none |
| 25 | Removed allergies | ALLERGY note 'removed' (4,780) | **don't migrate** | leave out; ask: removed problems (79,427) and medications too? |
| 26 | Status-unknown vaccines | VACCINELIST 'status unknown' (1,214) | note, **no label** | drop the label |
| 27 | SNOMED vs ICD-10 | SNOMED, else ICD-10; ICD-10 alongside on 99% | "do what we did for Asheville" | **User:** what did Asheville use? |
| 28 | Problem list source | athenaFlow list, every practice | OK, but the PM check was meant to keep only neuro-relevant problems | see section 4 |
| 29 | No visit link | - | yes | none |

## 4. Problem list: which problems are ONA's (Natalie #28, Sam's suggestion)

**The gap.** athenaFlow is shared by many practices and we pull every problem on an ONA patient's chart. By the location where
each problem was entered: ONA 33%, other practices 67% (Women's Care, Urology, Pediatrics, GI, Lung, Nephrology ...). Same
picture for medications (65% other) and allergies (66% other); immunizations 36% other.

**Sam's suggestion:** use PM billing (superbill / charges), or the PM appointment list and the diagnoses of those dates of service.
Both are the same data: PM `PatientVisit` / `PatientVisitDiags` = the diagnoses billed on each ONA visit. **We already have it** -
the Stage 1 encounter history export (Run 18): 395,501 visits 2006-2026, **all billed by Oregon Neurology Associates** (PM is
ONA-only), 984,041 diagnosis codes (699,740 ICD-10; 284,301 older ICD-9, before 10/2015).

**Tested on the T0 data** (problems that would load, matched to the same patient's PM-billed diagnoses):

| Problem entered at | Problems | ICD-10 billed by ONA (exact) | same ICD-10 category billed | never billed by ONA |
|---|---|---|---|---|
| ONA locations | 287,806 | 213,265 (74%) | 3,658 (1%) | 68,031 (24%) |
| Other practices | 610,877 | 13,536 (2%) | 4,650 (1%) | 584,553 (96%) |

(about 11,000 problems have no ICD-10 at all.)

**Reading it.**
- The two signals agree: ONA-entered problems are mostly billed by ONA; other practices' problems almost never are.
- Billing alone would drop 68,031 ONA-entered problems. Many are from the ICD-9 years (29% of PM codes are ICD-9 and we
  matched ICD-10 only), and some are never billed (for example a history problem the neurologist recorded).
- Billing adds what location alone misses: 18,186 problems another practice entered but ONA billed (for example a migraine first
  recorded by the PCP).

**Recommendation (for Sam and then Natalie):** keep a problem when
**(a) it was entered at an ONA location / by an ONA user, OR (b) its ICD-10 (or ICD-10 category) was billed by ONA in PM.**
About 306,000 problems instead of 898,000. All other practices' problems are left out (or, if Natalie prefers, listed in one
PROBLEMLIST note). Refinement: add ICD-9 matching for the pre-2015 visits.
For the other areas billing does not help: medications = ONA-entered + active ones from any practice (safety, interactions);
allergies = keep all practices (safety); immunizations = keep all.

**To discuss with Ken** (technical; short):
1. Are PM visit diagnoses (`PatientVisitDiags`) the complete record of ONA billing since 2006, or was anything billed in another system?
2. 'Florence Office' and 'Roseburg Office' (5,000 problems, 17,000 medications): ONA or another practice?
   (We can also read the location hierarchy ourselves - NA and its children, as for documents.)
3. "Patient Alert Notes" in PM: which column? (We will check the schema first, then ask only if it is unclear.)

## 5. Next steps, in order

| # | Who | Step |
|---|---|---|
| 1 | User | Asheville's problem-code rule (#27) |
| 2 | User + Sam | Agree the problem rule in section 4 (and medications / allergies) |
| 3 | Us | Exact counts with the documents' ONA rule (user + location hierarchy) + ICD-9 matching - one count query (user publishes) |
| 4 | Us | Schema report for PM "Patient Alert Notes" |
| 5 | User | Ken: the three questions in section 4 |
| 6 | Us -> user sends | Reply to Natalie: one-line thanks; #28 options with counts; removed problems / medications question; home phone rule; confidential (Genetic too?) |
| 7 | Us | One rebuild, tests first: ONA problem rule; removed allergies out; no 'status unknown' label; medication file split (historical / active); immunization site / route / units crosswalk; no vaccinator on patient-reported |
| 8 | Us | Documents: confidential in; Pharmacy Responses out; Friends and Family Release category |
| 9 | Us | Demographics: Patient Alert Notes + home phone rule + Preferred Name -> one new file |
| 10 | Sam | QA of the 20 test patients on the new build, before anything goes to athena Preview |

## 6. Update 12/11 afternoon (user's answers to the next steps)

- **#27 Asheville / Allscripts:** the Allscripts notes flow (`sdc-v3-agent/src/ehr/allscripts/migration/extract_progress_note_info_from_db.py`,
  `_resolve_icd10`) codes every diagnosis as **ICD-10**: the EHR's own ICD-10 for the term, else the native ICD-10, else ICD-9 ->
  ICD-10 through a manual override table, else the CMS GEM crosswalk. SNOMED is never used. It is the ENCOUNTER (assessment)
  flow - the problem list there went into the note text (Past Medical History), not a Problems spec file.
  For Oregon that means: **ICD-10 as Problem Code Type** (athenaFlow holds ICD-10 on 99% of problems; SNOMED kept nowhere, or
  only in the Problem Note). User / Sam to confirm before the rebuild.
- **ICD-9:** not used for the problem filter (user). Rule = ONA location / user OR ICD-10 (or ICD-10 category) billed by ONA in PM.
- **Pack 20261211.1 built (user publishes):** Q27A (every location with is_ona - resolves Florence / Roseburg), Q27B (problems,
  medications, allergies, immunizations by ONA location x ONA user), P3A-P3C (PM: columns named alert; patient-table note
  columns; alert tables with row counts). Q27 is on the heavy list.
- **Rebuild includes Problems:** yes - the ONA filter, the code type, End Date for inactive without one.
