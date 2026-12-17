# ONA Stage 2 clinical - full load (T0) and the catch-up after go-live (T1): plan (2026-12-09, DRAFT for review)

Scope: Stage 2 clinical data (problems, medications, allergies, immunizations, vitals, social / family / surgical history
via notes). Documents follow the same pattern later (section 9). Stage 3 encounters: section 10 (owned by the Stage 3 session).

## 1. Goal and acceptance criteria

Load every Stage 1 patient's clinical history once (T0), then, after athenaFlow is frozen at go-live, load only what was
created or changed in between (T1) - **without ever loading an item twice**.

- AC1 Every source item at T1 is counted exactly once: unchanged, Set 1 (insert) or Set 2 (update review). Counts add up
  to the T1 extract per area (reconciliation file).
- AC2 Set 1 never contains an item whose identity is already in the T0 baseline (hard rule, tested).
- AC3 Nothing is loaded into athena on an assumed re-import behaviour; Set 2 is only loaded per area after athena confirms
  the behaviour in writing (or a test in a non-promoted test practice proves it).
- AC4 Every T0 / T1 file is reproducible from the frozen raw extract + the builder version (run ids, sha256).

## 2. Facts this plan rests on (with source)

| Fact | Source |
|---|---|
| athena Preview is promoted to production - no experiments in Preview | user 12/09 |
| Problems / Medication / Allergies / Immunization: some fields are "used for duplicate check and can not be updated", others "updateable" | athena spec files (Nimbus\SpecFiles), header details |
| Vitals spec has no duplicate check (a re-sent vital may become a second copy) | Vitals Specifications.xlsx |
| Notesfield: one note per section; a re-import is APPENDED to the existing note; 4,000-character cap | Notesfield Specifications.xlsx |
| Every extract row carries a source identity: problem SPRID (permanent across edits), medication MID, allergy AID, immunization ID, observation OBSID, family-history src_id; plus DB created / updated dates (S01-S05) | EHR_S01..S08 queries |
| athenaFlow keeps versions: an edit can create a new row linked to the old one (XID / CHANGE); a replaced document becomes 'Replaced Document' | EHR_S01 rule R1, Q15 type list |
| Re-import behaviour is UNTESTED - the spec is the only source so far | - |

## 3. Timeline

| Step | When | What |
|---|---|---|
| T0 extract | now | every Stage 1 patient, S00-S08, through the agent (`clinical_extract_tool`, run id `clinT0_<date>`) |
| T0 build + validation outside athena | after T0 | athena files + reconciliation + defaults; ONA validates counts / samples; no Preview load before sign-off |
| T0 load to Preview (= production) | before go-live 1/19/2027, date from the client | user uploads; the accepted / rejected result is recorded as the **baseline** |
| Freeze | go-live, date from the client | athenaFlow read-only; interfaces (labs ...) stopped |
| T1 extract + delta | right after the freeze | same queries, same patients (+ new patients), diff against the baseline -> Set 1 + Set 2 |
| T2 sweep (optional) | 2-4 weeks after go-live | only if athenaFlow was not fully read-only; diff against baseline + T1 |

The shorter T0 -> freeze, the smaller Set 2. Sizing query before T1 (section 7) says how big it is.

**T0 cutoff (user 12/09): 11/30/2026 23:59.** The extract pulls everything (run `clinT0_20261209`, 97,886 patients, 196
batches); the T0 BUILD keeps items created in athenaFlow up to the cutoff (src_db_created; S01-S05), with their current
values. Items created from 12/01 are held for T1 (Set 1 inserts) - the newest records are the ones still being signed /
corrected, so this keeps them out of Set 2. Social / family / surgical history (S06-S08) have no created date in the
queries: they go into T0 whole; later lines arrive at T1 as new note lines. Rows with no created date: kept in T0 (listed).

## 4. Identity and fingerprint (how a change is recognised)

- **Identity** = (area, source id) after following the version chain back to the original item. Problems already use the
  permanent SPRID. Medications / allergies / immunizations / vitals: verify with the probe query (section 7) whether an edit
  keeps the id or creates a new linked row; if the latter, the T1 query maps the current row to its T0 original.
- **Fingerprint** = sha256 of the fields that go into athena for that row (code, dates, status, value, note text ...),
  normalised exactly as the builder writes them. Not the raw row - a change athena never sees is not a change.
- Notes: identity = (patient, note section, source line id); a note is never compared as one block.

## 5. The baseline (what athena has)

Saved after the T0 load, per row: run id, area, identity, fingerprint, athena file + row number, **accepted / rejected**
(from athena's load result / validate_load). Rejected rows are not "in athena": they come back at T1 as inserts once fixed.
Stored next to the frozen T0 raw extract (secure folder + S3, read-only, sha256 manifest).

## 6. T1 output

**Set 1 - inserts (load-ready athena files).** Identity not in the accepted baseline: new items, new patients, items
rejected at T0 and now valid, documents unsigned at T0 and signed since. Rule AC2 is enforced in code and tests.

**Set 2 - updates (review Excel + athena-format files kept aside).** Identity in the baseline, fingerprint changed, or the
item disappeared:

| Kind | Action column for the practice | Can it be automated later? |
|---|---|---|
| updateable field changed (status, stop date, note, dose) | "update in athena: was X, now Y" | yes, if athena confirms a re-send updates in place |
| key field changed (problem code / start date, medication id / start date, allergy code, vaccine code / date) | "inactivate / remove the old one; the new one is in Set 1" | problems / meds / allergies: re-send old as inactive if confirmed; immunizations: manual |
| removed / entered in error after T0 | "inactivate / remove in athena" | meds / allergies inactive if confirmed; else manual |
| new lines in a note section | "add to the note" | append once, if athena confirms append (spec says it appends) |
| vitals changed | "correct in athena" | no - vitals are never re-sent |

Each Set 2 row: patient (PM id, chart), area, item, **value as loaded at T0** (from the baseline), **value now**, action.
Both sets are PHI: secure share only.

**Reconciliation file**: per area - T1 rows, unchanged, Set 1, Set 2 by kind, out of scope (rule), with the rule id.

## 7. Queries to add

- **Probe (before T1, ideally before T0 load):** how athenaFlow links an edited medication / allergy / immunization / vital
  to its original (version columns), and how often items changed after being signed in the last 90 days (size of Set 2).
- **Sizing (just before T1):** per area, rows created / updated after the T0 extract start time (DB dates) - a cross-check;
  the snapshot diff stays the authority (removed items and S06-S08 have no dates).

Both are count-only report queries in a signed pack (user publishes).

## 8. Components (LLD)

| Component | Responsibility | Pattern |
|---|---|---|
| `clinical_extract_tool` (exists) | T0 / T1 extracts, ledger per run | - |
| `athena_clinical` builder (exists) | raw -> athena rows; emit identity + fingerprint per output row | Strategy per area (existing) |
| `clinical_baseline` (new) | freeze T0: identities, fingerprints, accepted / rejected from the load result; manifest + sha256 | - |
| `clinical_delta` (new) | T1 rows vs baseline -> Set 1 files, Set 2 Excel + files, reconciliation; refuses a baseline identity in Set 1 | Strategy per area for the diff rules; pure functions |
| CLI | `delta --baseline <run> --t1 <run> --out <folder>`; idempotent (same inputs -> same files) | - |

Failure modes handled: T1 batch failed (delta refuses an incomplete T1 run), patient missing at T1 (listed, not treated as
removed), builder rule changed between T0 and T1 (fingerprint computed with the T0 builder version for both, or the
difference reported), a note section over 4,000 characters (Set 2 manual).

## 9. Documents (later, same pattern)

Identity = athenaFlow document id (chain followed for replaced documents). Set 1: new documents, documents signed after
T0, addenda to loaded notes as their own document ("Addendum added after migration, to <title, date>"). Set 2: replaced /
corrected documents (old one to remove or mark). Document re-import behaviour is not in the spec: never re-sent.

## 10. Stage 3 encounters (for the Stage 3 session)

Needs a ledger athenaFlow visit -> athena appointment / encounter id created. T1: a changed visit updates that encounter
(if athena allows editing a closed encounter - ask athena), else an "Amended after migration" document or Set 2 manual.
A visit already in the ledger is never created again.

## 11. Open questions (who answers)

1. athena (through Sam): non-promoted test practice for re-import tests? Re-import behaviour per file (identical row /
   updateable field changed; vitals and documents duplicated?). Is Preview promoted as it stands, when, can a load be
   rolled back? Closed-encounter updates via API?
2. Client: production load date; freeze date (athenaFlow read-only, interfaces stopped).
3. Us (probe query): version chain per area.

## 12. Steps

1. Review this plan (user) - **checkpoint**.
2. T0 extract: plan (dry run, counts) -> send all batches -> fetch -> verify.
3. Builder: add identity + fingerprint columns to every output row (tests first).
4. T0 build -> ONA validation (counts, reconciliation, samples) -> Preview load (user) -> baseline frozen.
5. Probe + sizing queries (pack) -> run.
6. `clinical_delta` with tests first: AC1 reconciliation, AC2 no re-insert, each Set 2 kind, failure modes (synthetic data).
7. Dry rehearsal: T1-style extract on the 100 test patients now, diff against the T0 build (outside athena) - proves the
   machinery and shows real Set 2 sizes before go-live.
8. Freeze -> T1 extract -> Set 1 load (user) + Set 2 to the practice -> per-area automation only where athena confirmed.
