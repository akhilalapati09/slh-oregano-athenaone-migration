# Questions for athena - Oregon Neurology migration (DRAFT 2026-12-10, not sent)

For Sam to forward to the athena implementation / data-conversion contact. Counts only, no patient data.

---

**Subject:** Oregon Neurology data migration - 6 questions before the production load

Hi [athena contact],

We are preparing the Oregon Neurology (ONA) data for athenaOne (go-live 01/19/2027). The clinical import files are built
(problems, medications, allergies, immunizations, vitals, notes) and the document load is in preparation. Before anything
goes into Preview we need your answers on the points below - each one changes how we build or load the files.

**1. Is the Preview load promoted to production as it stands?**
We understand data loaded into Preview is later moved to production. Please confirm: is everything in Preview promoted
as is, when does that happen, and can a load be rolled back or removed before promotion? (This decides whether we may
use Preview for any testing at all.)

**2. Is there a test practice that is NOT promoted?**
We would like to test re-imports (question 3) without touching ONA's real data. Is there a sandbox or test practice for
the data-import files that never goes to production?

**3. What happens when a row is imported a second time?**
Between our first load and go-live, ONA keeps working in their old system, so we will send a catch-up file after go-live.
For each import file, please confirm what athena does when a row is sent again:

| File | Same row sent again | Row sent again with an "updateable" field changed (status, stop date, note ...) |
|---|---|---|
| Problems | ignored as a duplicate? | existing problem updated? |
| Medication | ignored as a duplicate? | existing medication updated? |
| Allergies | ignored as a duplicate? | existing allergy updated? |
| Immunization | ignored as a duplicate? | existing vaccine updated? |
| Vitals | the spec shows no duplicate check - is a second copy created? | - |
| Notesfield | the spec says the note is appended - confirmed? | - |
| Document | is a second copy created, or is it refused? | - |

Until we have your answer, our catch-up file will contain only items that are new, and everything that changed will go
to the practice as a list to update by hand - so nothing is ever loaded twice.

**4. Confidential documents.**
ONA has 6,511 documents marked confidential in their old system (Confidential 5,614, Genetic 896, Behavioral Health 1).
ONA wants them in athenaOne. Can the document import load them as restricted / confidential, or must staff mark them
after the load? If after, are they visible to all users until then? ONA asked for a short call with you on this.

**5. Attachments that are links, not files.**
25,032 attachments on ONA documents are links rather than files: 5,720 web addresses (mostly an outside image viewer)
and 19,232 paths that open an image viewer on a workstation. The document import takes files only. Can athena store a
link with a document (for example in a note), or is there another way you handle links from a legacy system?

**6. Encounters created through the API (Stage 3).**
For visit data that has no import file (review of systems, exam ...) we create the encounter through the athenaOne API.
If the visit changes in the old system after we created it, can the encounter be updated through the API after it has
been closed / signed? If not, what is the recommended way to add the correction (addendum, document)?

Two smaller items, if you can confirm:
- Notesfield: notes over 4,000 characters - is there a way to load a longer history for one section (we cut 3,538 notes)?
- Allergies: an allergy without a code your import accepts can only go into the allergy note. Is there any way to make
  such allergies trigger drug-allergy alerts (for example a name-based match on your side)?

Thank you,
[name]

---

## Why each question (internal - not for athena)

| # | What changes with the answer |
|---|---|
| 1 | If Preview = production with no rollback: no Preview load before ONA signs off (already our rule); no tests there |
| 2 | If yes: run the re-import test matrix there and switch on automatic updates per file (plan 2026-12-09 section 6) |
| 3 | Decides which part of T1 Set 2 can be loaded as files instead of a manual list |
| 4 | Decides whether the 6,511 confidential documents load at T0 or wait (Ken #14 asks for the group call) |
| 5 | Ken #6: leave out vs a note with the address |
| 6 | Stage 3 design - for the Stage 3 session; T1 rule for changed encounters |
| extra | 3,538 truncated notes; 101,066 note-only allergies (no alerts) - patient safety point also for ONA |

Sources: athena spec files (Nimbus\SpecFiles), T0 build 12/09 (`oregon_work/stage2/clinT0_20261209/build_cutoff_20261130`,
reconciliation.csv), reports Q18 (links), Q22 (confidential), plan `Plans/2026-12-09-stage2-clinical-t0-t1-delta-plan.md`.
