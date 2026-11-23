# Client migration ETL: architecture (athenaPractice PM → athenaOne)

Status: **implemented** (etl/sql, etl/run_etl.py). Owner: slh-data-migration-team.
Scope: turn a restored source database into athenaOne import files in a way that is easy to **understand**,
**debug** and **document**, and reusable for the next client with the same source system.

---

## 1. Principles

1. **Input → Processing → Output are separate layers.** Each layer has one job and can be inspected on its own.
2. **Never touch the source.** The restored PM database stays READ_ONLY; all ETL objects live in a separate working
   database that can be dropped at any time.
3. **One rule, one place.** Every transformation (phone, SSN, date, relationship...) is a named rule with an ID,
   implemented once and reused by every file. Today's inconsistencies (e.g. State/ZIP) disappear by construction.
4. **Mappings are data, not code.** Crosswalks (department, provider, appointment type, carrier, race, language...)
   are CSV files in git, loaded into tables. Changing a mapping never means editing SQL.
5. **Every value is explainable.** For each transformed field the processing layer keeps the source value, the
   output value and the rule outcome. Anything dropped, blanked or defaulted is logged as an issue.
6. **Every run is recorded.** Row counts per step, rule statistics, data-quality results and reconciliation are
   stored per run, so "what changed between run 3 and run 4" is a query, not an investigation.
7. **Idempotent and re-runnable.** Each step fully rebuilds its own output. Re-running is always safe.
8. **PHI stays in AWS.** Data lives in the box's SQL Server and the approved S3 folders. Logs and run metadata hold
   counts and rule names only. Laptops receive files only through the audited Download.

## 2. Big picture

![ETL architecture: restored source → src (input) → int (processing, with ref crosswalks) → out (output) → files; etl run metadata](architecture.svg)

Text version (for viewers that do not show images):

```
 Restored source (READ_ONLY)        Working database: oregano_migration (drop any time)
 +------------------------+    +---------------------------------------------------------------------------+
 | athenapm_oregano       |    |                     ref.*  crosswalks (CSV in git)                        |
 | dbo.* (PM tables)      |    |                              |                                            |
 +-----------+------------+    |                              v                                            |
             |                 |  1 · INPUT src.*       2 · PROCESSING xform.*      3 · OUTPUT out.*        |
             +---------------->|  views, used columns -> source | value | rule  -> exact athena columns ---+---> Files
                               |  codes decoded         include flag + reason      formatting only          |    run_N/ -> S3
                               |  no business rules     xform.issue (problems)                                |    -> Download
                               |                              |                          |                  |
                               |                              v                          v                  |
                               |                  etl.*  run log, step counts, rule stats, DQ, reconciliation |
                               +---------------------------------------------------------------------------+
```

| Layer | Schema | Object type | Purpose | Changes when |
|---|---|---|---|---|
| 1 · Input | `src` | views over the restored DB | **Contract** with the source: only used columns, snake_case names, MedLists codes decoded to text, no business rules | the source system/version differs |
| Reference | `ref` | tables loaded from `etl/ref/*.csv` | crosswalks PM → athena, athena valid-value lists | a mapping is decided or corrected |
| 2 · Processing | `xform` | tables rebuilt each run | apply rules; keep `*_src`, value, `*_rule`; write `xform.issue` | a rule changes |
| 3 · Output | `out` | views | athena files: column names/order only, **no logic** | athena template changes |
| Run metadata | `etl` | tables (append-only) | run, step, rule statistics, DQ results, reconciliation | every run |

## 3. Layer details

### 3.1 Input (`src`)
- One view per entity: `src.patient`, `src.guarantor`, `src.employer`, `src.patient_contact`, `src.policy`,
  `src.carrier`, `src.appointment`, `src.provider_facility`, `src.appt_type`.
- Selection only (which rows exist), e.g. `src.appointment` = patient appointments; **business filters such as
  "future, not canceled" belong to processing** so excluded rows can be counted and explained.
- Coded columns are exposed twice: the id and the decoded description (`marital_status_mid`, `marital_status_desc`).
- No PHI is copied: these are views on the frozen backup.

### 3.2 Reference (`ref`)
- `ref.xw_department`, `ref.xw_provider`, `ref.xw_appt_type`, `ref.xw_carrier_package`, `ref.xw_race`,
  `ref.xw_ethnicity`, `ref.xw_language`, `ref.xw_referral_source`: columns `pm_value`, `athena_value`, `notes`.
- `ref.athena_valid_value(field, value)`: allowed values from the athena import specs (sexual orientation, gender
  identity, relationship to insured, marital status codes...).
- Source of truth: CSV files under `etl/ref/<client>/` in git: reviewable, diffable, auditable. The pipeline
  reloads them each run. **Unmapped PM values** are listed by the data-quality step, never silently blanked.
- Starting point for each crosswalk: `sql/library/map_01_crosswalk_sources.sql` (PM values + usage counts).

### 3.3 Processing (`xform`)  (schema name `int` is reserved in SQL Server)
- One table per output entity: `xform.patient`, `xform.policy`, `xform.appointment`, keyed by the PM id
  (`patient_profile_id`, `patient_insurance_id`, `appointments_id`) plus `run_id`.
- For every field that a rule changes, two columns: `<field>_src` (as in PM) and `<field>` (sent to athena). The rule
  outcome is recorded in `xform.issue` whenever a value is blanked or left unmapped (example below).

  | `ssn_src` | `ssn` | `ssn_rule` |
  |---|---|---|
  | `123-45-6789` | `123456789` | `ok` |
  | `000-00-0000` | *(blank)* | `R-SSN-02 placeholder blanked` |

- Record-level outcome: `include_flag` + `exclude_reason` (e.g. `obsolete chart`, `appointment in the past`,
  `tertiary policy`), so the output is `WHERE include_flag = 1` and every excluded row is still visible.
- `xform.issue(run_id, entity, record_key, field, rule_id, severity, detail)`: one row per problem
  (blanked SSN, invalid phone, unmapped department...). This is the **debugging hub**.
- Rules are inline SQL functions in `xform` (e.g. `xform.fn_phone`, `xform.fn_ssn`, `xform.fn_state`, `xform.fn_zip`,
  `xform.fn_date_mdy`, `xform.fn_rel_to_insured`), so one definition serves all three files.

### 3.4 Output (`out`)
- `out.demographicsmatch`, `out.patientinsurance`, `out.appointment`: `SELECT` from `xform.*` with the athena
  header names in the exact order. No CASE, no joins beyond `xform.*`.
- Column order is checked against `etl/meta/column_map.csv` by a test, so a template change is caught.
- Export: `/data/extracts/run_<N>/<file>.csv` (+ S3 copy), then the app's audited Download. CSV = RFC 4180: comma
  separated, values with a comma/quote/line break in double quotes, empty value = empty field (never the text NULL).
- Raw input: `/data/extracts/run_<N>/raw/{patient,policy,appointment}.csv` = the `src` views exactly as read from PM
  (before any rule), so input and output of the same run can be compared side by side. Text is cut at 4000 chars,
  line breaks/tabs become a space so each record stays on one line.

### 3.5 Run metadata (`etl`)
| Table | One row per | Holds |
|---|---|---|
| `etl.run` | run | run_id, started/finished, status, who, rules version (git commit), client |
| `etl.step` | run × step | step name, rows in, rows out, duration, status, error message |
| `etl.rule_stat` | run × entity × rule | how many records each rule touched (e.g. `R-PHONE-01 invalid → blank: 312`) |
| `etl.dq_result` | run × check | data-quality check, threshold, actual, pass/fail, blocking? |
| `etl.recon` | run × entity | source count = output count + excluded count (must balance) |

## 4. Pipeline steps

| # | Step | Does | Idempotent because | Fails the run when |
|---|---|---|---|---|
| 00 | init | create working DB, schemas, `etl.*`, functions (if missing) | `IF NOT EXISTS` / `CREATE OR ALTER` | cannot create objects |
| 10 | input | (re)create `src.*` views | `CREATE OR ALTER VIEW` | a source column is missing (source contract broken) |
| 20 | reference | reload `ref.*` from CSV | truncate + load | CSV malformed / duplicate pm_value |
| 22 | EHR MRN | reload `ref.ehr_mrn` from `s3://…/<client>/inbound/ehr_mrn_crosswalk.csv` (EHR export, PHI) | truncate + load | file has no `pm_patient_id`/`ehr_mrn` column (missing file = empty, DQ-13 warns) |
| 30 | processing | rebuild `xform.patient`, `xform.policy`, `xform.appointment`, `xform.issue` | truncate + insert | SQL error |
| 40 | data quality | run checks → `etl.dq_result` | per run_id | a **blocking** check fails (e.g. unmapped department on a future appointment, duplicate match key) |
| 50 | output | (re)create `out.*`, export files | new `run_<N>` folder | export error |
| 60 | reconcile | `etl.recon` + summary report | per run_id | counts do not balance |

Runner: `etl/run-etl.sh <client> [--from-step N]` on the box (same pattern as the existing box scripts), started
from a **Run ETL** button in the monitor app with live step progress. `--from-step 30` re-runs processing only
(e.g. after a crosswalk change) without touching earlier steps.

## 5. How you debug (no query editing, no re-run)

| Question | Query (TablePlus or the app's SQL tab) |
|---|---|
| Why is this patient's phone blank? | `SELECT home_phone_src, home_phone, home_phone_rule FROM xform.patient WHERE client_record_number = '100234'` |
| What did rule X do this run? | `SELECT * FROM etl.rule_stat WHERE run_id = 7 ORDER BY records DESC` |
| Which departments are still unmapped? | `SELECT field, detail, COUNT(*) FROM xform.issue WHERE rule_id = 'R-XW-DEPT' GROUP BY field, detail` |
| Why is this appointment missing from the file? | `SELECT include_flag, exclude_reason FROM xform.appointment WHERE appointments_id = 556677` |
| What changed between two runs? | compare `etl.rule_stat` / `etl.recon` for run 6 vs run 7 |
| Does the file match the source? | `SELECT * FROM etl.recon WHERE run_id = 7` |

## 6. Documentation set (lives next to the code)

| Document | Answers | Kept current by |
|---|---|---|
| `etl/ARCHITECTURE.md` (this) | how the pipeline is built and why | design changes |
| `etl/RULES.md` | every rule: ID, input, output, examples, edge cases | same commit as the rule's SQL |
| `etl/MAPPING.md` (from today's `sql/oregon_migration_queries/1_pm_extract/PM_MAPPING.md`) | athena column → source column → rule ID | generated from `etl/meta/column_map.csv` |
| `etl/RUNBOOK.md` | how to run, re-run, read results, common failures | operations changes |
| `etl/ref/<client>/*.csv` | the client's mapping decisions | the mapping owner |
| Run report (per run) | counts, rule stats, DQ, reconciliation, no PHI | generated by step 60 |

## 7. Folder layout

```
etl/
  ARCHITECTURE.md  RULES.md  MAPPING.md  RUNBOOK.md
  run-etl.sh                      # runner on the box (steps 00-60)
  sql/
    00_init.sql                   # working DB, schemas, etl.* tables
    functions/fn_*.sql            # one file per rule family (phone, ssn, address, dates, relationships)
    10_src_views.sql              # input contract
    20_ref_tables.sql             # ref.* definitions (data comes from CSV)
    30_int_patient.sql  31_int_policy.sql  32_int_appointment.sql
    40_dq_checks.sql
    50_out_views.sql
    60_reconcile.sql
  meta/column_map.csv             # athena file, column, order, source, rule_id -> drives MAPPING.md + order test
  ref/oregano/xw_*.csv            # crosswalks for this client
  ref/athena_valid_values.csv
  tests/
    rules_test.sql                # each rule on synthetic values (no PHI)
    regression_vs_v1.sql          # new out.* vs current sql/oregon_migration_queries/1_pm_extract PM_E01-E03 output, row for row
```

## 8. Testing

| Level | What | Data |
|---|---|---|
| Rule tests | every `fn_*` against expected outputs, incl. edge cases (11-digit phones, placeholder SSNs, `St.` states) | synthetic |
| Contract test | `src.*` views compile and expose every expected column | metadata only |
| Template test | `out.*` column names/order = `column_map.csv` = athena header sheets | metadata only |
| Regression | new `out.*` = today's `sql/oregon_migration_queries/1_pm_extract PM_E01-E03` output (except deliberate fixes, listed) | restored DB, compared on the box, counts reported |
| Reconciliation | every run: source = output + excluded | every run |

## 9. Reuse for the next client

- Same source system (athenaPractice PM): copy nothing but `etl/ref/<newclient>/*.csv`; run with `<newclient>`.
  The working DB is named `<client>_migration`.
- Different source system (e.g. eCW): write a new `10_src_views.sql` that exposes the **same `src.*` contract**;
  processing, output and documentation are reused.

## 10. Decisions taken (and alternatives considered)

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Engine | T-SQL on the box's SQL Server | Python/pandas | data never leaves the database; set-based and fast on full tables; the team already debugs in SQL/TablePlus |
| Input layer | views | copied tables | the source is a frozen backup, so a copy adds storage and no value |
| Processing layer | tables | views | heavy transforms computed once per run; debugging queries are instant |
| Crosswalk storage | CSV in git → `ref.*` | edited directly in TablePlus | reviewable, versioned, auditable; rebuilt identically every run |
| Explainability | `*_src` / value / `*_rule` columns + `xform.issue` | logs only | answers "why" with a query, per record |
| Orchestration | bash runner + app button | SQL Agent / Airflow | matches existing box scripts; no extra services on a temporary box |
