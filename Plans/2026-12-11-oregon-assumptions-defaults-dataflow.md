# Oregon Neurology (ONA) -> athena: data flow, assumptions and defaults (high level)

12/11/2026. For Sam and for the project documentation. Counts only, no patient data.
Numbers: Stage 1 = Run 18; Stage 2 = first full clinical build T0 (data created up to 11/30/2026).
Detail behind every number: `defaults.csv` / `reconciliation.csv` of the T0 build, and the internal cross-check workbook
`Oregon\internal\Oregon_stage2_crosscheck_with_Sam_20261211.xlsx`.

Status legend: **Client** = confirmed by ONA (Ken / Natalie) · **Spec** = forced by the athena import spec ·
**Ours** = our default, not yet confirmed · **Open** = needs a decision.

---

## 1. The picture in one diagram

```mermaid
flowchart LR
  subgraph ONA["ONA network (read-only)"]
    PM[(PM database<br/>SQL Server)]
    EHR[(athenaFlow EHR<br/>Oracle)]
    SH[(File shares<br/>NSCIMS01 / NSCEMR01)]
    AG[Sync agent on ONA0067]
  end
  PM --> AG
  EHR --> AG
  SH --> AG
  AG -- "SQS request / S3 result" --> S3[(SLH S3<br/>raw extracts)]
  S3 --> B1[Stage 1 ETL]
  S3 --> B2[Stage 2 clinical builder]
  S3 --> B3[Document index builder]
  B1 --> F1[Demographics, CRN,<br/>Insurance, Appointments]
  B2 --> F2[Problems, Medication, Allergies,<br/>Immunization, Vitals, Surgical history,<br/>Notes]
  B3 --> F3[Document index +<br/>files in S3]
  F1 & F2 & F3 --> U[Uploaded by us in athena<br/>Preview = becomes production]
```

- We never write to ONA's systems. Every query goes through the agent (signed, read-only).
- **PM is the master for patients.** Patients, insurance and appointments come from PM. Everything clinical comes from athenaFlow.
- athena Preview is promoted to production, so **nothing is loaded "to try it"**. Everything loads only after it is checked and ONA has signed off.

## 2. Which data goes to which athena file

### Stage 1: PM (done, Run 18)

| Data | Source | athena file | Key rules |
|---|---|---|---|
| Patients | PM `PM_E01` | Demographicsmatch | live patients in scope; Preferred Name left blank when it equals First Name (fixed 12/10, file not regenerated yet) |
| Legacy IDs | PM + EHR chart link | Clientrecordnumber | Legacy Patient ID (PM ID) + **Legacy EHR ID (athenaFlow chart ID)**. This is the key Stage 2 uses |
| Insurance | PM `PM_E02` | Patientinsurance | policies of the patients above |
| Appointments | PM `PM_E03` | Appointment | future appointments only |

### Stage 2: clinical (T0 built 12/09, not loaded)

| Data | athenaFlow source | athena file (structured) | Goes to a note instead | Left out | T0 structured |
|---|---|---|---|---|---|
| Problems | problem list `S01` | **Problems** (SNOMED, else ICD-10) | uncoded → PROBLEMLIST; symptoms of / hospitalized for / risk of → PASTMEDICALHISTORY | ruled out / rule out / question of; entered in error | 893,972 |
| Medications | medication list `S02` | **Medication** (NDC; RxNorm where present) | uncoded and supplies → MEDICATIONLIST | entered in error | 1,442,810 |
| Allergies | allergy list `S03` | **Allergies** (only if the code is one athena accepts) | uncoded and removed → ALLERGY | – | 31,967 |
| Immunizations | immunizations `S04` | **Immunization** (CVX/CPT + date) | refused, status unknown, no code → VACCINELIST | – | 665,870 |
| Vitals | observations `S05` | **Vitals** (9 vital names) | – (athena has no vitals note section) | non-numeric values, spec failures | 3,625,693 |
| Social history | observations `S06` | – (no athena file) | basics only → SOCIALHISTORY | non-basic items; sexual and abuse history never pulled | – |
| Family history | `S07` | – (no athena file) | all → FAMILYHISTORY | – | – |
| Surgical history | observations + S/P problems `S08` | **Surgicalhistory** (needs a procedure code) | basics → SURGICALHISTORY | non-basic items | 1 |
| All notes | (above) | **Notesfield**: one note per section per patient | | | 256,544 notes / 1.88 M lines |

Every row is either loaded structured, put in a note, or left out with a reason. `reconciliation.csv` proves the totals:
11,872,499 rows extracted = 10,346,835 data rows + 1,525,664 lookup rows. 7,397 rows were created after 11/30 and are held for the catch-up load.

### Stage 2: documents (separate track)

| Data | Source | athena | Key rules |
|---|---|---|---|
| Notes, letters, scans | `S09`-`S12` + file shares | **Document** index; files in S3 under `<PatientID>/<DocId>_<name>` | owner OR signer is one of ONA's 400 users; PDF and images as they are (no conversion); unsigned / on hold → review list; confidential held out (6,511); PM-stored files planned |

### Stage 3: encounters (not started)

Visit-level data athena has no import file for (ROS, exam, review of visit). Done later through the v3-agent. The approach is still open.

## 3. Assumptions (what everything above stands on)

| # | Assumption | Status |
|---|---|---|
| A1 | Patients in Stage 2 = exactly the Stage 1 PM patients who have an athenaFlow chart (97,178 of 97,886; 707 have no chart) | Client (707 open with Ken) |
| A2 | athena finds each patient by Record Number Category **Legacy EHR ID** = athenaFlow chart ID, loaded in Stage 1 | Ours, built on Stage 1 |
| A3 | Name, DOB and sex on clinical rows come from PM, not athenaFlow | Client (PM is master) |
| A4 | Full history, every year, every stage | Client 12/09 |
| A5 | T0 = data created up to 11/30/2026. Anything later comes in a catch-up load (T1) after go-live: Set 1 new items (load-ready), Set 2 changed items (review first) | Ours (user 12/09); the freeze date is Open |
| A6 | A note can only be loaded once (athena appends on re-import), and is cut at 4,000 characters | Spec |
| A7 | athena shows its own code descriptions (SNOMED, FDB, CVX), not ONA's wording | Spec |
| A8 | Stage 1 demographics are in athena before any clinical file loads; vitals and surgical history are configured in the practice first | **Open**: not checked |
| A9 | Load order: historical medications before active medications, in **two files** | Spec. **Not built yet** (we produce one file) |
| A10 | We upload the files; ONA validates in Preview before the next file | Ours |

## 4. Defaults (rules applied in the build)

| Area | Default | Rows | Status |
|---|---|---|---|
| Problems | SNOMED code if present, else ICD-10 (ICD-10 also kept alongside) | 723,003 / 170,969 | Client |
| | Ruled out / rule out / question of: not migrated | 1,951 | Client 12/02 |
| | History of: structured, keeps its status | 3,796 | Client 12/02 |
| | Inactive / resolved: structured inactive, with End Date when known | 204,483 | Client |
| | Removed from the list: structured inactive | 79,427 | Ours (based on client's "current status") |
| | Never closed: active | 689,489 | Ours. **Open**: all of them active? |
| | Symptoms of / hospitalized for / risk of → note | 81 | Ours |
| Medications | NDC, RxNorm where present | 1,442,778 / 32 | Ours |
| | Stopped and removed → inactive | 881,399 | Client |
| | Stop Reason blank (athenaFlow codes ≠ athena list) | 799,250 | Ours |
| | Uncoded and supplies → note | 119,792 / 557 | Ours |
| Allergies | Structured only with an accepted code; no name matching | 31,967 | User 12/09 |
| | Uncoded → note (**no drug-allergy alerts**) | 96,286 | User 12/09. ONA must know |
| | Removed → note labelled "removed" | 4,780 | Ours |
| | Reactions written into the note, not athena's reaction field | 538 | Ours |
| | "No known drug allergies": nothing to send (flag empty in athenaFlow; athena can't import it anyway) | 0 | **Open**: where does ONA record it? |
| Immunizations | Given and patient-reported load as given (athena has no status) | 665,870 (628,740 reported) | Ours, spec-forced |
| | Refused / status unknown / no code → note | 5,190 / 1,214 / 18 | Ours |
| | Site / route / units sent as stored (athena ignores invalid ones) | site invalid on 29,267 rows | **Open**: crosswalk needed |
| Vitals | 9 vital names, units rewritten to athena's values, trailing zeros removed | 943,637 / 294,866 | Spec |
| | Non-numeric values left out | 19,430 | Ours |
| Social history | Basics only (smoking, tobacco, vaping, alcohol, drugs, marital status, occupation), every value with its date | 1.33 M lines | Client "basics". The list itself is Ours |
| Surgical history | Basics → note; coded S/P problems → structured | 230,602 lines / 1 row | Client "basics". The list itself is Ours |
| Notes | One per section per patient, newest first, every line dated; over 4,000 characters → newest kept + "[list shortened]" | 256,544 / 3,538 cut | Spec + Ours |

## 5. What Sam and we still need to agree on

Short list. Each one is a row in the cross-check workbook.

1. Split Medication into historical + active files (spec). Rebuild only.
2. Who checks that the athena practice is configured (vitals, surgical history) and the Stage 1 load is in place?
3. Re-QA of the 20 test patients on the T0 build before Preview.
4. Immunizations: crosswalk for site / route / units; blank Vaccinator on patient-reported doses.
5. Active problems / medications: all never-closed items active, or only recent ones?
6. Inactive problems without an End Date (5,966): athena will stamp the import day.
7. Catch-up (T1): the freeze date, and how to handle items deleted after 11/30.
8. Still with ONA: 707 patients, NKDA, the social / surgical basics lists, confidential documents, Preferred Name file, department / provider crosswalk.
