# Oregano migration — query pack (athenaPractice PM + athenaFlow EHR → athenaOne)

## Start here

| You are | Read / do |
|---|---|
| Reviewer (client, auditor) | This file, then `README_clinical_signoff.md`. Sign sections 5 (audit gates + document-user allowlist) and 6 (decisions D1–D15). |
| Client IT / EHR admin | Run `4_ehr_audit/EHR_A0_access_check.sql` first: any table that errors needs a read-only `SELECT` grant to `ONASMARTLINKS`. |
| Client clinical / ops lead | Fill the `ours_y_n` column of `EHR_A7_document_users.sql` Query A: it decides whose documents are migrated (a document is the practice's when one of its users owns or signed it; location of care is not used). Until it is signed, `practice_owned` shows `UNCONFIRMED` and nothing is excluded. |
| Migration team | Follow the run order below; put the signed user IDs (PVIDs) into the `ona` CTE of `EHR_S09`. |

**What this folder contains — and what it does not.** Queries and documentation only: no data, no passwords, keys or
connection details, no server names. It is safe to share as is. Logins are entered by the person running the query.

**Handling results**

| Files | Output | Can the result be shared? |
|---|---|---|
| `1_pm_extract/PM_E01`–`E03`, `3_ehr_extract/EHR_S00`–`S10` | patient data (PHI) | **No.** Review on the machine where it runs (migration box / ONA0067). Never copy, screenshot, email or paste into chat. |
| `PM_E00`, `2_pm_audit/PM_A1`–`A2`, `4_ehr_audit/EHR_A0`–`A5` | counts, codes, location / facility names | Yes, e.g. to attach to the sign-off. |

All queries are read-only (`SELECT` only); none changes data in PM or the EHR.

## Contents

All migration queries in one place, in run order. `PM_` = PM database (`athenapm_oregano`, SQL Server, read-only restore
on the migration box). `EHR_` = athenaFlow EHR (Oracle `ML`, read-only login `ONASMARTLINKS`, run on ONA0067).
`E`/`S` = extraction, `A` = audit. Every query is read-only.

```
oregon_migration_queries/
  README.md                         this index
  README_clinical_signoff.md        clinical (EHR) sign-off pack: scope, rules, document mapping, audit gates, decisions
  1_pm_extract/                     PM -> athena import files                                  (migration box, PHI)
    PM_E00_profile.sql                lookup values + counts to verify assumptions (no PHI)
    PM_E01_demographicsmatch.sql      athena Demographicsmatch   (1 row per patient)
    PM_E02_patientinsurance.sql       athena Patientinsurance    (1 row per active policy per type)
    PM_E03_appointments_future.sql    athena Appointment         (future, non-canceled)
    PM_E04_included_patient_ids.sql   PM-included PatientIds = patient list for the clinical extract (version 1)
    PM_MAPPING.md                     column-by-column mapping, transformations, open items
    PM_README_schema_summary.md       PM tables used and how they join
  2_pm_audit/
    PM_A1_facility_scope.sql          PM database: patients per PM facility, cross-facility visits, facilities in use
    PM_A2_ehr_link.sql                migration database: EHR chart link per facility, crosswalk orphans (after ETL)
  3_ehr_extract/                    EHR clinical segments S00-S10, VERSION 1 BY PERSON (:pm_patient_id)  (ONA0067, PHI)
  3_ehr_extract_all_patients/       VERSION 2 ALL PATIENTS: same S00-S09 without the person condition (GENERATED - do not
                                    edit; ehr_bridge/build_all_patient_queries.py)                       (ONA0067, PHI)
  4_ehr_audit/                      EHR audits A0-A5: access, ID spaces, location allowlist, linkage, privacy (counts)
```

**How the EHR files are run in bulk.** `ehr_bridge/clinical_extract.py` on ONA0067 writes one CSV per query to a local
folder there (PHI stays on ONA0067): `--ids-file pm_ids.txt` (version 1, the PM-included patients from `PM_E04`, in
batches of 500) or `--all` (version 2, every PM-linked patient, no person condition). Resumable with `--resume`.

**How the PM files are actually produced.** `PM_E01`–`E03` are the first-version extract queries and the reference
for column order and content. The production files come from the ETL in `etl/` (same rules plus documented fixes, see
`etl/RULES.md`), which also produces Encounter history, the Provider worksheet and Clientrecordnumber (`Legacy Patient ID` +
`Legacy EHR ID`). `etl/tests/regression_vs_v1.py` proves the ETL output equals these queries except the listed fixes.
The monitor app's SQL library lists the `PM_E` files under "athenaOne".

**Run order**

| Step | Where | Files |
|---|---|---|
| 1 | PM database (SSMS) | `PM_E00` (verify assumptions), `PM_A1` (facility scope evidence) |
| 1b | migration box | ETL run (`etl/RUNBOOK.md`) → `PM_A2` (EHR link evidence, database `oregano_migration`) |
| 2 | ONA0067 | `EHR_A0` (access) → `EHR_A1`–`A5` (audit evidence, location allowlist worksheet) |
| 3 | client | signs `README_clinical_signoff.md` sections 5–6 (location allowlist, decisions) |
| 4 | ONA0067 | `EHR_S00`–`S10` reviewed on sample patients → clinical extraction |

**PHI:** files marked PHI return patient data — run and review where the data lives (migration box / ONA0067) only;
never copy, screenshot or email results. Audit files return counts and names of locations / facilities only.
