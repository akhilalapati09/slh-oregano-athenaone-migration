# Runbook

## Run
Prerequisites: the client box is **running** (monitor app → Start instance), the AWS profile `slh-migration-deployer`.

```
cd C:\Users\lovin\Akhil\Jobs\Oregano
python etl\run_etl.py oregano                   # full run: build, check, export files (+ S3 copy)
python etl\run_etl.py oregano --no-export       # build and check only
python etl\run_etl.py oregano --from-step 21    # after editing a crosswalk CSV: reload + reprocess + export
python etl\run_etl.py oregano --from-date 2026-12-01   # only appointments on/after a date (default: all, past + future)
python etl\run_etl.py oregano --go-live         # unmapped department/provider/appointment type stop the run
```

Files (output) in `/data/extracts/run_<N>/`: `demographicsmatch`, `patientinsurance`, `appointment_future`,
`appointment_history`, `encounter_history`, `provider_worksheet`, `clientrecordnumber` (.csv). Raw input as read from PM in `run_<N>/raw/`:
`patient`, `policy`, `appointment`, `encounter`, `encounter_diagnosis`, `encounter_procedure`, `provider`. On the box, copied to
`s3://slh-migration-files-…/oregano/extracts/run_<N>/` → monitor app → **Box files** tab → select → **Download selected to this PC**.

## Sync staging run (Phase 1)
When the sync controller's `status` shows `status=building batches_loaded=n/n waiting_for=etl-done`, every batch of the run
is in the staging database `oregano_stage` on the box. Controller sub-commands run as a one-off task of the controller task
definition (`aws\deploy.ps1 -Action sync-run -Client oregano -Command "<sub-command and arguments>"`; it waits for the task
and prints its exit code), shown below as `controller <sub-command>`. The SQL scripts run on the box (`.\deploy.ps1 -Action shell -Client oregano`), with
the sa password fetched on the box into `SQLCMDPASSWORD` exactly as `etl/sql/stage/00_stage_init.sql` describes.
**Do not deploy the controller while a run is `loading` or `building`**: a deploy restarts the current batch load or load
build from its start (restart-safe, but slow). Always deploy with an explicit `-ImageTag`; with `latest`, one-off tasks and
the service can run different code.

Before the first run:
- A one-off task running `status` must succeed and `/tmp` must be writable in the container.
- Confirm the box carries the tag `Workload=data-migration`, or every staging load is AccessDenied.
- A rehearsal with real data shares the staging database, state table and prefixes with production; plan it as the real
  L001 or reject it.
- Patient identifiers travel inside SQS command bodies (PM PatientProfileIds / PatientIds) and SSM command text
  (PatientProfileIds) by design; the queues are encrypted and TLS-only; nothing is logged. Results carry counts, codes,
  keys and hashes.

```
# laptop: put the two staging scripts where the box can read them
aws s3 cp etl\sql\stage\00_stage_init.sql s3://slh-migration-files-…/oregano/inbound/sql/
aws s3 cp etl\sql\stage\20_appt_clinical_link.sql s3://slh-migration-files-…/oregano/inbound/sql/
# box: once per box, BEFORE the first run reaches loading (the loader writes into it; re-running is harmless)
aws s3 cp --recursive s3://slh-migration-files-…/oregano/inbound/sql/ /tmp/sql/
sqlcmd -S localhost -U sa -C -b -d master -v STAGE_DB="oregano_stage" -i /tmp/sql/00_stage_init.sql
# box, after every batch is loaded: appointment <-> clinical links (one count row per segment, counts only);
# independent of the ETL - it does not read the link table - so before or after the next step. Check the counts on the
# first run (time zones of EHR dates vs PM appointment times; PM facility names vs EHR locations)
sqlcmd -S localhost -U sa -C -b -d master -v STAGE_DB="oregano_stage" -i /tmp/sql/20_appt_clinical_link.sql
rm -rf /tmp/sql
# laptop: the ETL against the staging database; note the run number N it prints ("run N on i-...")
python etl\run_etl.py oregano --src-db oregano_stage
# the controller builds load L001 from ETL run N (refused with ETL_EXPORT_MISSING if run_N was not exported, and with
# ETL_EXPORT_STALE if run_N was exported before the run's last batch was staged: run the ETL again)
controller etl-done --etl-run N
controller status                     # status=awaiting_approval ... load_id=L001
# review s3://slh-migration-files-…/oregano/athena-loads/L001/reconciliation.json: "balanced": true, counts per file,
# "population": not_in_run 0 for every file (an export of the wrong database or an older ETL run is not balanced)
controller approve-load L001 --by "<name>"   # copies the load's athena files to L001/approved/ (not _hashes/, not the report)
# or refuse it: the run becomes failed and a new migration run may be started
controller reject-load L001 --by "<name>" --reason WRONG_ETL_RUN
```
`reconciliation.json` holds counts, key columns and codes only; the files next to it are PHI. `approve-load` refuses an
unbalanced load (`LOAD_UNBALANCED`) unless `--allow-unbalanced` is given after review. A refused build (status keeps
`etl_run=N` without a `load_id` change, controller log `load_refused ... code=...`) is fixed at its cause and confirmed with
`controller etl-done --etl-run N` again (the same or a newer N). A run that failed in loading (`status`: `failed_in=loading`,
e.g. SQL Server not ready on four attempts in a row) goes back to loading with `controller resume` - nothing is
extracted again. A run that failed in `extracting` (`failed_in=extracting`) can be resumed with `controller resume`: its
failed steps are sent again with new ids, verified batches are kept.

Operator notes for every sync run:
- Use the same `--from-date` (the default) for every ETL run that feeds the sync; a different value on a later cycle
  removes old appointments from both files and, once appointments are diffable, produces false `deleted in source`
  cancellations.
- The ETL issue count "not a patient appointment" is always 0 on a sync run (only ApptKind 1 is extracted).
- A batch failing with `PM_EXTRACT_FAILED` names the table; find the offending row at the source.
- `status` line `invalid_pm_ids=N`: N listed PM PatientIds do not match `[A-Za-z0-9-]{1,20}` after trimming; their EHR
  data and documents are not extracted (the rest of the batch is). Fix the id at the source.
- If `status` shows `agent_unavailable` with nothing outstanding, run `resume`. Exit code 3 during a long batch clears
  itself when the result arrives.
- `command_failed code=StaleState` means the state changed meanwhile; check `status` and repeat the command.
- First real load: compare one non-ASCII value between PM and staging.
- Do not import `provider_worksheet.csv`, `clinical/EHR_S00_patient_scope.csv` or the `*_B` lookup files into athena.
- Import only from `approved/` of a load whose `approve-load` printed `approved` and whose run is `delivered`.
`documents.csv` lists the documents of the load; their files stay under `<client>/sync/documents/` - delivering the
documents themselves to athena is a separate manual step. Nothing reaches athena without `approve-load`.

## Delta cycle (Phase 2)
After the migration load is approved, the controller's service loop starts a delta run by itself every
`SYNC_INTERVAL_HOURS` (stack parameter `SyncIntervalHours`, default 24) when no run is in progress, or as soon as possible after
`controller sync-now`. The FIRST delta starts at the next tick after the migration load is approved: import L001 into
athena before you approve L002. `pause-schedule` before approving L001 if the first delta must not start at once. A run `awaiting_approval` or `agent_unavailable` blocks the next cycle until it is
approved, rejected, resumed or failed. The delta re-extracts only the touched patients (changed in PM, changed in the
EHR, or new) and stages them; then, per cycle:

```
controller status                     # phase=delta status=building waiting_for=etl-done; "touched patients=N ..."
python etl\run_etl.py oregano --src-db oregano_stage              # the ETL on the FULL staging database; note run N
controller etl-done --etl-run N       # refused ETL_RUN_NOT_NEWER unless N is newer than the baseline load's ETL run
controller status                     # status=awaiting_approval load_id=L00x, or outcome=empty
# review s3://slh-migration-files-…/oregano/athena-loads/L00x/reconciliation.json (counts per file: added, changed,
# removed, sent; appointment cancellations; excluded; notes)
controller approve-load L00x --by "<name>"                         # or: controller reject-load L00x --by ... --reason ...
```
- `outcome=empty`: nothing changed since the last approved load: nothing to approve; the cycle's marks move on by
  themselves. A delta that touched no patient ends `empty` straight after its bootstrap, without loading or the ETL.
- A delta load holds only new or changed rows. Deleted appointments arrive in `appointment_cancel.csv`
  (`Appointment Cancel Reason` = `deleted in source`); patients or encounters gone from the export are counted
  `removed` and not sent; deleted clinical entries are not detected (additions and changes only). Clinical rows and
  documents of a patient the ETL excludes (not in demographicsmatch) are never sent, only counted (`excluded`).
- `clientrecordnumber.csv` holds NEW keys only (number + category): a returning patient or a newly linked EHR MRN
  yields an insert row for an existing patient. Import it in INSERT mode, never in update/replace mode: an update-mode
  import of this partial file would blank every other patient's numbers. Confirm the import mode with athena before the
  first delta import; until it is confirmed, the delta CRN file is NOT imported (see "EHR MRN" below).
- Appointment deltas work ONLY if `Appointment Record Number 1` carries the PM appointment id from the migration load
  (L001) onwards. While it is empty (today's ETL), every delta says `appointments: not diffed - unsafe key (baseline
  carried forward; ...)` and `status` / `approve-load` print a warning: the appointment files of the last diffed state
  are carried into each load unchanged and no appointment row is sent - the changes are deferred, not lost, but they
  are only delivered once both the baseline and the export carry the id. Populating the column after L001 makes the
  next delta refuse the appointments as `key changed since baseline` (still carried, load not balanced): that needs a
  decision on re-sending the appointments; it is not automated. A REPEATED appointment id keeps the appointments
  pending too. Only in the current export (warning "a repeated Appointment Record Number 1"): fix the data at the
  source. Already in the BASELINE (warning "... in the baseline"): the baseline is carried into every later load, so a
  source fix cannot clear it - that needs a re-migration of the appointments.
- `key changed since baseline`: a file's key columns differ from the baseline load's - the file is not compared, its
  baseline is carried forward unchanged and the load is not balanced. For a PM file (a full export every cycle) its
  changes stay pending and go out once the key is settled; for a clinical file or documents (only the touched patients'
  rows each cycle) that cycle's changes go out only when the patient is touched again, or with
  `controller sync-now --full-snapshot` once the key is settled. `--allow-unbalanced`
  approves such a load after review (a load with no file to send is then approved without copies: only the marks move).
  `reject-load` leaves every mark where it was: the next cycle finds the same changes again.
- `failed_in=planning`: the previous PM snapshot, a patient list or the changed-ids file could not be used
  (`PM_BASELINE_MISSING`, `PATIENT_LIST_MISSING`, `CHANGED_IDS_MISSING` or a snapshot code in the controller log).
  Re-baseline with `controller sync-now --full-snapshot`: that delta ignores the previous snapshot and re-extracts EVERY
  listed patient (long; the load still sends only real changes). `status` shows `full_snapshot=true` for it.
  First `snapshot_pm` on the real database: a non-numeric or negative primary key fails delta planning with
  `BAD_SNAPSHOT_ROW`.
- After changing an ETL rule or crosswalk that changes which patients are included, run `sync-now --full-snapshot`.
- A future-dated stop date passing in the EHR (problem/medication/allergy status derived from the current date) is
  delivered only when the patient is next touched; a policy that terminates between cycles leaves the export and is only
  counted `removed`.
- Run EXPLAIN PLAN for `changed_patients.sql` and compare the EHR server time with a `DB_UPDATED_DATE` before enabling
  deltas.
- Never delete (or lifecycle-expire) anything under `athena-loads/` or `sync/<run>/snapshots/`: deltas need them.
- An L001 approved before the `last_load` mark existed (controller before M6) must be approved once more
  (`controller approve-load L001 --by "<name>"`; nothing is copied again) so the mark is written.
- Scheduled deltas have no attachments step: documents added after go-live are not delivered by deltas.

## EHR MRN (Clientrecordnumber file)
athena's CRN import holds ONE category/number pair per row, so each patient gets **two rows**: custom field **Legacy Patient ID**
= PM PatientId (`record_category`, also the match key in every other file) and **Legacy EHR ID** = athenaFlow EHR chart MRN
(e.g. `593779-2470001`, `ehr_record_category`). Both custom fields must exist in athena (Gear > Practice Manager > Custom
Fields) before import. The migration load (L001) sends the full file. A delta load sends NEW keys only and is imported in
INSERT mode, never update/replace (an update-mode import of a partial file blanks the numbers of every patient missing from
it); the import mode is confirmed with athena before the first delta import, and until then the delta CRN file is not
imported. Refresh the crosswalk before the go-live run:

1. On **ONA0067**, SQL Developer, connection `cpoemr`: run
   `@\\tsclient\C\Users\lovin\Akhil\Jobs\Oregano\sql\tools\ehr_mrn_export.sql` (F5). It writes
   `Exports\ehr_mrn_crosswalk.csv` on this laptop and shows only a row count. **The file holds identifiers (PHI).**
2. `python etl\run_etl.py oregano --upload-ehr-mrn Exports\ehr_mrn_crosswalk.csv` - checks the file (counts only) and
   uploads it to `s3://slh-migration-files-…/oregano/inbound/ehr_mrn_crosswalk.csv` (replaces the previous one).
   Then **delete the local file**.
3. `python etl\run_etl.py oregano --from-step 22` - reloads it on the box (step 22) and rebuilds everything after it.

The same EHR MRN is also sent in `demographicsmatch.csv` as `Record Number Category 2` = Legacy EHR ID / `Client Record Number 2` (the last two columns; blank when the patient has no single EHR chart).

No file uploaded yet = `clientrecordnumber.csv` is empty and DQ-13 warns; nothing else changes. Checks: DQ-14 patients
with no EHR chart, DQ-15 patients linked to 2+ EHR charts (left out for review), DQ-16 one EHR MRN on 2+ patients.

## Read the results (database `oregano_migration`, TablePlus or the app's SQL tab)
| Want | Query |
|---|---|
| Last runs | `SELECT * FROM etl.run ORDER BY run_id DESC` |
| Steps of a run | `SELECT * FROM etl.step WHERE run_id = <N>` |
| Does it balance? | `SELECT * FROM etl.recon WHERE run_id = <N>` |
| Data quality | `SELECT * FROM etl.dq_result WHERE run_id = <N>` |
| What each rule did | `SELECT * FROM etl.rule_stat WHERE run_id = <N> ORDER BY records DESC` |
| Why is a value blank? | `SELECT * FROM xform.issue WHERE entity = 'patient' AND record_key = <PatientProfileId>` |
| Source vs output for a patient | `SELECT ssn_src, ssn, home_phone_src, home_phone FROM xform.patient WHERE client_record_number = '<PatientId>'` |
| Why is a record not in the file? | `SELECT include_flag, exclude_reason FROM xform.appointment WHERE appointments_id = <id>` |
| Unmapped values to add to a crosswalk | `SELECT field, src_value, COUNT(*) FROM xform.issue WHERE outcome = 'unmapped' GROUP BY field, src_value ORDER BY 3 DESC` |

## Fill a crosswalk
1. Find the PM values: run `Map · crosswalk sources` in the app, or the *unmapped values* query above.
2. Add rows to `etl\ref\oregano\<crosswalk>.csv`: `pm_value` exactly as PM shows it, `athena_value`, optional `notes`.
3. Re-run from step 21. The issue count for that rule drops; `--go-live` passes when nothing is unmapped.

## When a run fails
| Step | Typical cause | Fix |
|---|---|---|
| 10_src | source column missing (different PM version) | adjust `10_src_views.sql` only |
| 21_ref_load | duplicate `pm_value` in a CSV | remove the duplicate row |
| 40_dq | blocking check failed (duplicate match key, unmapped value on `--go-live`) | `SELECT * FROM etl.dq_result WHERE run_id = <N>` |
| 55_export | box disk or S3 permission | monitor app → Box files / S3 scope |
| 60_recon | counts do not balance | `SELECT * FROM etl.recon WHERE run_id = <N>`: a join dropped rows |

All ETL objects live in `oregano_migration`; dropping that database removes everything. The restored source
database `athenapm_oregano` is only read.
