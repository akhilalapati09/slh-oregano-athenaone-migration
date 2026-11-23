# Oregon Migration Sync - Standalone Transfer Application - Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.
> Execute **one milestone at a time** (M0 → M7); each milestone ends with working, tested software and a stop for the user.

**Goal:** One standalone application that (Phase 1) migrates every in-scope patient from the client's PM (athenaPractice,
SQL Server) and EHR (athenaFlow, Oracle) - patient → all appointments → the clinical information of each appointment, plus
patient-level clinical lists and document attachments - into athena import files, and then (Phase 2) keeps running and
produces **delta** import files for every patient / appointment / clinical entry that is new or changed in the old system
after the migration, until cutover.

**Architecture:** Outbound-only. ECS cannot connect into the client network (proven 2026-11-19), so an **agent** on ONA0067
long-polls an **SQS command queue**, reads PM and EHR **read-only** with fixed named queries (no raw SQL from the
network), uploads results to **S3** with a server-verified SHA-256 and reports on an **SQS result queue**. A **controller**
on **ECS Fargate** owns the work: it plans patient batches, tracks every patient in **DynamoDB**, loads the uploaded rows
into a **staging database** on the existing migration box (SQL Server), runs the **existing, signed-off ETL** against that
staging database (`SRC_DB` parameter - no rule rewrites), and builds athena import files per **load**. Phase 2 is the same
pipeline driven by change detection: PM row-fingerprint snapshots + EHR `DB_UPDATED_DATE` watermarks find touched
patients, the agent re-extracts only those, and an **output diff** (row hash of each athena-ready row vs the previous load)
emits only new/changed rows. Every athena load waits for a human approval before delivery.
Patterns: Command / message queue with polling worker; Strategy registries (agent command handlers, athena sinks);
Snapshot-diff change data capture; Idempotent upsert keyed on source IDs; Ports & adapters at the AWS / DB boundaries.

```
ONA0067 (client)                                   AWS us-east-1 (ours)
┌──────────────────────────────┐  443 outbound  ┌───────────────────────────────────────────────────────────────┐
│ oregon_sync agent            │ ─────────────▶ │ SQS commands / results (+DLQs)                                 │
│  PM  (SQL Server, read-only) │  receive cmd   │ S3  oregano/sync/<run>/{pm,ehr,attachments,snapshots}/...      │
│  EHR (Oracle, read-only)     │  PutObject     │ ECS controller ── DynamoDB (patients, batches, loads, marks)   │
│  attachments drop folder     │  send result   │      │  SSM                                                     │
└──────────────────────────────┘                │      ▼                                                         │
                                                │ migration box (SQL Server): oregano_stage ─ ETL ─ out.* views  │
                                                │      └─▶ S3 oregano/athena-loads/<load_id>/ (approve → athena) │
                                                └───────────────────────────────────────────────────────────────┘
```

**Tech Stack:** Python 3.15 on ONA0067 (`oracledb` thin, `python-tds` (pure Python SQL Server driver, no ODBC/admin needed),
`boto3`, `keyring`); Python 3.12 container on ECS Fargate (`boto3`); SQS, S3, DynamoDB (on-demand), ECS, ECR, CloudWatch
Logs; existing migration box + `etl/run_etl.py`; CloudFormation via `aws/deploy.ps1`; pytest with fakes, `botocore.stub.Stubber`,
and the local Docker SQL Server 2022 / Oracle 11g XE stub databases used earlier for query checks.

**Spec:** this document's *Design* section (decisions agreed with the user 2026-11-23). Read before starting:
- Memory: `C:\Users\lovin\.claude\projects\C--Users-lovin-Akhil-Jobs-Oregano\memory\ehr-access-network.md`, `crn-custom-fields-hold.md`
- `ehr_bridge/clinical_extract.py` (batched v1 queries by PM PatientId, read-only transactions, ORA retry, resume) and `ehr_bridge/segment_test.py` (statement parsing, binds)
- `sql/oregon_migration_queries/README_clinical_signoff.md` (clinical scope, rules, document mapping, 11g SQL rules)
- `etl/run_etl.py`, `etl/RUNBOOK.md`, `etl/RULES.md`, `etl/sql/10_src_views.sql` (PM tables the ETL reads), `etl/sql/50_out_views.sql`
- `aws/README.md`, `aws/deployer-policy.json`, `aws/monitor/migration_monitor.py` (`AwsFacade`: SSM run, power)
- `ehr_bridge/preflight.py` + `ehr_bridge/ona0067_preflight_20261119_051358.txt` (what ONA0067 can reach)
- Superseded: `Plans/2026-11-23-ehr-document-transfer-to-ecs.md` (document-only version; its Tasks 1-5 ideas are folded into M1/M2 here)

## Design

### What the user decided (2026-11-23)
1. **Phase 1 - migration, patient-centric:** for each patient pull all appointments; each appointment carries its clinical
   information; plus patient-level clinical lists and attachments.
2. **Phase 2 - catch-up:** after the migration, keep running and push the missing pieces - new patients, new/changed
   appointments and their clinical information - until cutover.
3. **Transport:** SQS process (agent polls; no inbound connection).
4. **Push to athena:** athena import files for both phases (Phase 2 = small delta files). *(My call, offered to the user:
   files are what athena's import team loads for history; the athena API is for live scheduling. The sink is a Strategy
   (`AthenaSink`) so an API sink can be added for Phase 2 later without redesign - not built now.)*

### Data units
| Unit | Key | Contents |
|---|---|---|
| Patient bundle | PM `PatientProfileId` (+ `PatientId` = Legacy Patient ID) | PM rows of the patient in the 11 PM tables the ETL reads; EHR rows of every chart linked to the PatientId (segments S00-S10); attachment files whose metadata row has that PM_PATIENT_ID |
| Appointment | PM `AppointmentsId` | PM appointment + visit (`PatientVisit`, diags, procs) + the EHR clinical entries linked to it (link rule below) |
| Batch | `batch_id` | 500 patients (Phase 1) or the touched patients of one sync cycle (Phase 2, chunks of 500) |
| Load | `load_id` `L001`, `L002`… | one set of athena import files: L001 = full migration, L002+ = deltas |

**Appointment ↔ clinical link** (M0 confirms the exact key): EHR clinical rows carry the signed note's ID and date
(`src_` trace columns of S01-S09). Rule: (1) exact key between EHR `APPT` / note and PM `Appointments` if M0 finds one;
(2) else same PM patient + same calendar date (+ same location when both present) → linked; (3) otherwise the entry stays
patient-level (never dropped). Stored as `stage.appt_clinical_link(appointments_id, segment, src_record_id, rule)`.

### Phase 1 flow
1. Controller: `start-run --phase migration` → agent `snapshot_pm` (fingerprints of every in-scope PM row, Phase 2 baseline)
   + `list_patients` (PatientProfileIds passing the PM inclusion rule) + `snapshot_ehr_mark` (DB server time = EHR watermark).
2. Controller plans batches of 500 patients; ≤ 3 batches in flight; per batch: `extract_pm`, `extract_ehr`, `extract_attachments`.
3. Each upload is verified in S3 (size + SHA-256), then the **loader** upserts the batch into `oregano_stage` on the box
   (delete-by-patient, then insert - idempotent).
4. When every batch is loaded: run the ETL with `src_db=oregano_stage` → `out.*` views → **load builder** writes L001 files
   + `reconciliation.json`, records every output row's hash in `stage.out_row_hash`, and marks L001 `awaiting_approval`.
5. Operator reviews counts and runs `approve-load L001` → files copied to `oregano/athena-loads/L001/approved/` for delivery.

### Phase 2 flow (every `SYNC_INTERVAL_HOURS`, default 24, or `sync-now`)
1. Agent `snapshot_pm` → controller diffs against the previous snapshot → touched PatientProfileIds (new, changed or deleted rows in any of the 11 tables, mapped to their patient).
2. Agent `changed_ehr(since=<watermark - 1 h overlap>)` → PM PatientIds with any EHR row created/updated since (via `EXTID`), new watermark.
3. Union = touched patients → batches → same extract / verify / upsert as Phase 1.
4. ETL on `oregano_stage`; load builder computes row hashes, diffs against `stage.out_row_hash` → **delta files** with only
   new/changed rows (Demographicsmatch, Patientinsurance, Appointment future/history, Encounter history, Clientrecordnumber,
   clinical files, documents). Deleted/cancelled appointments go out as cancellations (`Appointment Cancel Reason`), never silently dropped.
5. Clientrecordnumber in a delta holds **new patients only** and is flagged *insert, do not update* (athena blanks CRNs missing from an update-mode CRN file - spec "Common Issues").
6. Delta load waits for `approve-load`. An empty delta (no changes) is recorded and not delivered.

### Security & PHI (HIPAA minimum necessary)
- Agent AWS identity (IAM user created by an AWS admin): SQS receive/delete/visibility on commands, send on results,
  `s3:PutObject` + `s3:AbortMultipartUpload` on `oregano/sync/*` only. **No S3 read/list/delete.**
- Agent secrets (AWS key, PM SQL login, EHR password) in Windows Credential Manager via `keyring` (per user, DPAPI). The
  storing the two DB passwords there was approved by the user 2026-11-23 (unattended runs need them).
- DB access read-only: Oracle `SET TRANSACTION READ ONLY` (as `clinical_extract.py`); SQL Server login with `db_datareader` only,
  `SET TRANSACTION ISOLATION LEVEL READ COMMITTED`, `SET LOCK_TIMEOUT 30000`; agent `check` fails if the login has any write permission.
- SQS bodies: command params may contain PM PatientProfileIds (encrypted queue); results carry counts, reason codes, S3 keys,
  hashes. Never names, DOB, MRN, note text, file paths. Logs: counts + codes; exceptions logged as class name only.
- S3 keys never contain patient data (batch ids, segment names, content hashes). Bucket default encryption; `DataClassification=PHI` tags.
- Load on the client servers: extraction window `EXTRACT_WINDOW` (default `19:00-06:00` local) for Phase 1; Phase 2 batches are small and may run any time.

### Decisions (change only with the user)
| # | Decision | Why |
|---|---|---|
| D1 | Outbound polling agent over SQS | ECS cannot reach ONA0067; user chose SQS |
| D2 | Ship raw PM tables (native shape) into `oregano_stage`; run existing ETL with `src_db` = `oregano_stage` | Reuses signed-off rules unchanged (10_src views read `$(SRC_DB)`) |
| D3 | EHR clinical shipped as the signed-off S00-S10 query output (athena-shaped, `include_flag` + reason) | Already reviewed by the client; same rules in both phases |
| D4 | PM change detection = row-fingerprint snapshot diff (HASHBYTES per row); timestamps only as an optimisation after M0 confirms them | Catches updates **and deletes** without trusting timestamp columns |
| D5 | EHR change detection = `DB_UPDATED_DATE`/`DB_CREATE_DATE` watermark with 1 h overlap | Present on every clinical table (dictionary checked 2026-11-23); versioned rows (XID) create new rows |
| D6 | Delta = output diff of athena-ready rows (`stage.out_row_hash`) | One mechanism for PM and EHR files; only changed rows reach athena |
| D7 | State in DynamoDB (on-demand), single controller task | Per-patient status for ~98k patients + deltas; conditional writes |
| D8 | athena delivery = files + manual `approve-load`; `AthenaSink` Strategy (`FileSink` now) | athena loads history from files; human gate before anything leaves |
| D9 | Agent = per-user Scheduled Task (no admin); journal makes restarts safe | Not admin on ONA0067 |

## Global Constraints
- Line length 130; `from __future__ import annotations`; module docstring with run examples; dataclasses; pure functions tested first; match `ehr_bridge` style.
- Oracle SQL must be **11g-compatible**: `ROWNUM` (no `FETCH FIRST`), no `LATERAL`/`APPLY`/`ON OVERFLOW`, no `WITH` name equal to a table it reads. Run the 11g container check before shipping any EHR query.
- ONA0067: Python 3.15, no admin, `py -m pip install --user`, every dependency pinned in `oregon_sync/agent/requirements.txt` with a verified py3-none or cp315 wheel.
- Region `us-east-1`; bucket `slh-migration-files-366218099789-us-east-1`; prefixes `oregano/sync/` (agent writes) and `oregano/athena-loads/` (controller writes).
- Names `slh-migration-oregano-sync-<component>`; tags as `aws/README.md` (`Application` = `oregon-migration-sync`, `DataClassification` = `PHI`, `Workload` = `data-migration`).
- Every network/DB call has a timeout (botocore connect 10 s / read 60 s / standard retries 3; Oracle `call_timeout` 3,600,000 ms as `clinical_extract.CALL_TIMEOUT_MS`; SQL Server login timeout 15 s, query timeout 3,600 s).
- Synthetic data only in tests and fixtures (`TESTPATIENT`, DOB `01/15/1970`).
- The project folder is not a git repository: "Checkpoint" = run the full suite `py -B -m pytest oregon_sync ehr_bridge/tests etl/tests aws/tests -q -p no:cacheprovider`; `git init` first if the user agrees.
- Nothing is deployed to AWS, installed on ONA0067, or delivered to athena without the user's explicit go-ahead.

## Review Focus
1. **A patient merged or marked obsolete in PM between runs** (`pstatus` → `O`) → the next delta must not resend their old rows as new; they appear in the delta report as `excluded: obsolete chart` and no athena row is created. Test in Task 6.2.
2. **Appointment rescheduled** (same `AppointmentsId`, new date/time) → delta carries one updated appointment row, not a new appointment plus the old one. Test in Task 6.3.
3. **Appointment deleted in PM** (row gone from the snapshot) → delta carries it as a cancellation with reason `deleted in source`, never silently dropped. Test in Task 6.3.
4. **EHR entry edited after migration** (new XID version row, old row superseded) → delta carries the current version only, once. Test in Task 6.2 (watermark overlap must not double-send).
5. **Agent offline for days / laptop-style sign-out on ONA0067** → controller marks the cycle `agent_unavailable` after 2 h without results, keeps the watermark unchanged, and the next cycle catches up everything since the last good watermark. Test in Task 4.3.

---

## M0 - Prerequisites and recon (no product code; ends with a short findings note)

### Task 0.1: Access and facts we must have before building M2
**Files:** Create `Plans/2026-11-23-oregon-sync-M0-findings.md`; Create `sql/tools/pm_change_columns.sql`, `sql/tools/ehr_appt_link_probe.sql`
- [ ] **Step 1:** Confirmed by the user 2026-11-23: (a) **read-only access to the live PM database** - yes; (b) storing the PM and EHR passwords in Windows Credential Manager on ONA0067 for unattended runs - **approved**; (c) AWS permissions (deployer-policy additions in Task 3.1 + IAM user `slh-migration-oregano-sync-agent`) - **the user applies them as AWS admin**. Still to collect and record in the findings note (no secrets in the note): PM server name, port, database name and read-only login name as seen **from ONA0067**, and the extraction window (default `19:00-06:00`).
- [ ] **Step 2:** Write `pm_change_columns.sql` (read-only, counts/metadata only): `INFORMATION_SCHEMA.COLUMNS` for the 11 tables in `etl/sql/10_src_views.sql` where column name LIKE `%Modified%`, `%Created%`, `%Updated%`, or data type `timestamp`/`rowversion`; plus per table `COUNT(*)` and `SUM(CASE WHEN <col> IS NULL THEN 1 ELSE 0 END)`. Run on the box against `athenapm_oregano` (restored copy) via the monitor app SQL tab. Record which tables have a trustworthy change column.
- [ ] **Step 3:** Write `ehr_appt_link_probe.sql` (11g, counts only): does `ML.APPT` carry a PM appointment id (`EXTERNALID`-like column per `etl/meta/emr_dictionary/columns.csv`) and what share of signed notes in the last year share patient + date with exactly one APPT row. Run on ONA0067 in SQL Developer; record the link rule M5 will use.
- [ ] **Step 4:** Extend `ehr_bridge/preflight.py` with a `--pm` section: TCP 1433 (or given port) to the PM server, login, `SELECT HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'INSERT')` must be 0, 1-row read of each of the 11 tables (Y/N only). Test: extend `ehr_bridge/tests/test_preflight.py` with the permission-check pure function (`pm_write_perm_status(rows) -> str`).
- [ ] **Step 5:** Stop. Show the user the findings note. M2 depends on (a); M5 depends on Step 3.

## M1 - Shared protocol and agent runtime

**Package layout created in M1-M2** (`oregon_sync/` at repo root, tests beside each package):
```
oregon_sync/common/protocol.py        messages (agent + controller share it)
oregon_sync/common/keys.py            S3 key builders (no PHI)
oregon_sync/agent/{config,journal,loop,uploader,main}.py
oregon_sync/agent/sources/{pm,ehr,attachments}.py
oregon_sync/agent/handlers.py         Strategy registry of named commands
oregon_sync/agent/tests/...           oregon_sync/common/tests/...
```

### Task 1.1: Protocol and S3 keys
**Files:** Create `oregon_sync/__init__.py`, `oregon_sync/common/__init__.py`, `protocol.py`, `keys.py`; Test `oregon_sync/common/tests/test_protocol.py`, `test_keys.py`
**Interfaces (produces):**
- `PROTOCOL_VERSION = 1`; `KINDS = ("ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark", "changed_ehr", "extract_pm", "extract_ehr", "extract_attachments")`
- `REASONS` = `REQUIRED_BLANK, ID_SCIENTIFIC_NOTATION, DUPLICATE_DOCUMENT_ID, PATH_OUTSIDE_ROOT, NAME_PATH_MISMATCH, FILE_MISSING, FILE_EMPTY, FILE_LOCKED, FILE_TOO_LARGE, UPLOAD_FAILED, MANIFEST_CHANGED, QUERY_FAILED, OUTSIDE_WINDOW, BAD_PARAMS`
- `@dataclass(frozen=True) Command(command_id: str, run_id: str, kind: str, params: dict, issued_at: str, version: int = 1)`
- `@dataclass(frozen=True) Artifact(s3_key: str, sha256: str, size: int, rows: int)` - one uploaded file
- `@dataclass(frozen=True) Item(ref: str, status: str, reason: str | None = None)` - per-row/per-file outcome (`ref` = document id or table name; never a patient name)
- `@dataclass(frozen=True) Result(command_id: str, run_id: str, kind: str, status: str, counts: dict[str, int], artifacts: tuple[Artifact, ...] = (), items: tuple[Item, ...] = (), data: dict = field(default_factory=dict), error_code: str | None = None, finished_at: str = "")` - `status` `ok | partial | failed`; `data` only for small machine values (watermark timestamps, id lists ≤ 5,000)
- `class ProtocolError(ValueError)` with `code` (`BAD_JSON, BAD_VERSION, UNKNOWN_KIND, MISSING_FIELD, BAD_REASON, TOO_LARGE`); `encode(msg) -> str` (raises `TOO_LARGE` over 240 KB), `decode_command(body) -> Command`, `decode_result(body) -> Result`
- `keys.batch_prefix(client, run_id, batch_id) -> str` → `f"{client}/sync/{run_id}/batches/{batch_id}/"`; `keys.part_key(client, run_id, batch_id, source, name) -> str` → `batch_prefix(...) + f"{source}/{name}"` (`source` ∈ `pm, ehr, attachments`); `keys.snapshot_key(client, run_id, table) -> str` → `f"{client}/sync/{run_id}/snapshots/{table}.csv.gz"`; `keys.document_key(client, sha256, suffix) -> str` → `f"{client}/sync/documents/{sha256[:2]}/{sha256}{suffix.lower()}"` (content-addressed, shared across runs)
- [ ] **Step 1: Failing tests:** `test_command_round_trip`, `test_result_round_trip_with_artifacts_and_items`, `test_bad_messages_raise_typed_error` (parametrised: `{`, version 2, kind `"rm -rf"`, missing field), `test_free_text_reason_rejected` (reason `"Smith, John"` → `BAD_REASON`), `test_oversize_message_rejected`, `test_keys_have_no_input_names`.
- [ ] **Step 2:** Run `py -B -m pytest oregon_sync/common -q` → FAIL (module missing).
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run → PASS.  - [ ] **Step 5: Checkpoint.**

### Task 1.2: Uploader, journal, polling loop
**Files:** Create `oregon_sync/agent/{__init__,uploader,journal,loop}.py`; Test `oregon_sync/agent/tests/test_uploader.py`, `test_loop.py`
**Interfaces:**
- Consumes: Task 1.1.
- Produces:
  - `sha256_file(path: Path, chunk: int = 1 << 20) -> tuple[str, int]`
  - `class Uploader(s3, bucket: str, multipart_over: int = 5 * 1024**3)`; `put(path: Path, key: str, sha256_hex: str) -> None` - ≤ limit: `put_object(..., ChecksumSHA256=b64(sha), Metadata={"sha256": sha})`; larger: `upload_file(..., ExtraArgs={"ChecksumAlgorithm": "CRC64NVME", "Metadata": {"sha256": sha}})`; `class UploadError(RuntimeError)` with `transient: bool` (connection/timeout/`SlowDown`/`RequestTimeout`/`InternalError`/`ServiceUnavailable`/`ExpiredToken` → True; `BadDigest`/`AccessDenied`/other → False)
  - `class Journal(path: Path)`: `get(command_id) -> str | None`, `put(command_id, encoded_result) -> None` (JSON lines, append + `os.fsync`)
  - `@dataclass(frozen=True) Message(body: str, receipt: str)`; `class Queue(Protocol)`: `receive(wait_s: int) -> list[Message]`, `delete(receipt)`, `extend(receipt, seconds)`, `send_result(body)`; `class SqsQueue(Queue)` (boto3 adapter, `MaxNumberOfMessages=1`, `WaitTimeSeconds=20`)
  - `class TransientFailure(RuntimeError)`
  - `run_once(queue, journal, ctx, registry, heartbeat_s=60, visibility_s=900) -> str` → `idle | done | replayed | transient | rejected`; `run_forever(queue, journal, ctx, registry, stop: Callable[[], bool], sleep=time.sleep) -> None` (backoff `min(300, 2**n) + uniform(0, 1)` after `transient`)
  - Order on success: journal → send → delete. Duplicate `command_id` → resend journaled result, delete, `replayed`. `ProtocolError` → failed result (if id readable), delete, `rejected`. `TransientFailure`/connection error → keep message, `transient`. Other exception → failed result with `error_code=type(e).__name__`, journal, send, delete.
- [ ] **Step 1: Failing tests:** `test_put_sends_base64_sha256` (Stubber), `test_bad_digest_permanent`, `test_slowdown_transient`, `test_success_order_journal_send_delete`, `test_duplicate_delivery_replays_without_rerun`, `test_transient_keeps_message_and_no_journal`, `test_bad_message_deleted_with_failed_result`, `test_unexpected_error_reports_class_name_only`, `test_heartbeat_extends_visibility`, `test_backoff_grows_and_resets`.
- [ ] **Step 2:** Run → FAIL.  - [ ] **Step 3:** Implement.  - [ ] **Step 4:** Run → PASS.  - [ ] **Step 5: Checkpoint.**

## M2 - Agent sources and commands (needs M0 Step 1 access)

### Task 2.1: PM source (live SQL Server, read-only)
**Files:** Create `oregon_sync/agent/sources/{__init__,pm}.py`, `oregon_sync/agent/sql/pm/` (one `.sql` per table, generated - see Step 3); Test `oregon_sync/agent/tests/test_pm_source.py` (unit, fake connection) + `test_pm_source_docker.py` (integration, marked `docker`, runs against the local SQL Server 2022 container with stub tables built from the athenaPractice dictionary as in the 2026-11-20 checks)
**Interfaces (produces):**
- `PM_TABLES = ("PatientProfile", "PatientRace", "Guarantor", "Employer", "PatientContacts", "PatientRelationship", "PatientInsurance", "Appointments", "PatientVisit", "PatientVisitDiags", "PatientVisitProcs")` - patient-owned rows; `PM_REFERENCE = ("DoctorFacility", "MedLists", "InsuranceCarriers", "ApptType", "Language")` - shipped whole each run
- `PATIENT_KEY: dict[str, str]` - how each table reaches `PatientProfileId` (direct column or join; Guarantor/Employer via `PatientProfile.GuarantorId/EmployerId`; Diags/Procs via `PatientVisit`)
- `class PmSource(connect: Callable[[], Connection])`:
  - `list_patients() -> list[int]` - PatientProfileIds passing the inclusion rule used by `etl/sql/30_xform_patient.sql` (status not `Obsolete%` and `pstatus <> 'O'`) - obsolete patients are still listed with a flag so the ETL can explain them: returns `list[tuple[int, bool]]` (id, included)
  - `extract(patient_ids: Sequence[int], out_dir: Path) -> dict[str, int]` - one gzip CSV per table in `PM_TABLES` with **all columns** (`SELECT t.*`), rows for those patients only, header = source column names; ids passed via a temp table `#ids` (bulk insert in chunks of 1,000), never string-built SQL; returns rows per table
  - `extract_reference(out_dir: Path) -> dict[str, int]`
  - `snapshot(out_dir: Path) -> dict[str, int]` - per table in `PM_TABLES`: `(pk, patient_profile_id, HASHBYTES('SHA2_256', CONCAT_WS('|', <all columns cast to nvarchar>)))` to gzip CSV
  - `assert_read_only() -> None` - raises `PermissionError("PM_WRITE_PERMISSION")` if `HAS_PERMS_BY_NAME` shows INSERT/UPDATE/DELETE
- Session settings on connect: `SET TRANSACTION ISOLATION LEVEL READ COMMITTED; SET LOCK_TIMEOUT 30000; SET NOCOUNT ON`.
- [ ] **Step 1: Failing tests:** `test_extract_uses_temp_table_not_string_sql` (fake cursor records statements; no patient id appears in any SQL text), `test_snapshot_hash_changes_when_any_column_changes` (docker), `test_extract_returns_only_given_patients` (docker, 3 synthetic patients, ask for 2), `test_obsolete_patient_listed_with_flag` (docker), `test_write_permission_detected`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; generate `sql/pm/<table>.sql` with a small generator `oregon_sync/agent/sql/build_pm_sql.py` from `PATIENT_KEY` (+ a `--check` mode used by a test so files never drift, same idea as `ehr_bridge/build_all_patient_queries.py`).
- [ ] **Step 4:** Run (`-m "not docker"` and, with the container up, `-m docker`) → PASS.  - [ ] **Step 5: Checkpoint.**

### Task 2.2: EHR source (Oracle, reuse signed-off queries)
**Files:** Create `oregon_sync/agent/sources/ehr.py`; Modify `ehr_bridge/clinical_extract.py` only to expose a reusable function (no behaviour change for the existing CLI); Test `oregon_sync/agent/tests/test_ehr_source.py`
**Interfaces (produces):**
- `class EhrSource(db: clinical_extract.Db)`:
  - `extract(pm_patient_ids: Sequence[str], out_dir: Path, segments: Sequence[str] = SEGMENTS) -> dict[str, int]` - runs the v1 batched queries (`clinical_extract.query_jobs` + `batch_job`) for exactly these PM PatientIds into `EHR_Sxx_*.csv.gz`; `SEGMENTS = ("S00", "S01", "S02", "S03", "S04", "S05", "S06", "S07", "S08", "S09", "S10")`
  - `server_time() -> str` - `SELECT TO_CHAR(SYSTIMESTAMP, 'YYYY-MM-DD"T"HH24:MI:SS') FROM DUAL`
  - `changed_patients(since: str) -> list[str]` - distinct PM PatientIds (via `ML.EXTID`, space `1488220451000640`) with a row in `PERSON, APPT, DOCUMENT, PROBLEM, MEDICATE, ALLERGY, OBS, ORDERS, IMMUNIZATION, FAMILYHEALTHHISTORY` where `DB_CREATE_DATE >= :since OR DB_UPDATED_DATE >= :since` - new file `oregon_sync/agent/sql/ehr/changed_patients.sql`, 11g syntax, one bind
- Exposed from `clinical_extract.py`: `extract_for_ids(db: Db, ids: list[str], out: Path, segments: list[str]) -> dict[str, int]` (the body the `--ids-file` path already runs).
- [ ] **Step 1: Failing tests:** `test_extract_for_ids_matches_cli_output` (fake DB from `ehr_bridge/tests/test_clinical_extract.py::FakeDb`), `test_changed_patients_single_bind_and_11g_syntax` (reuse `segment_test` statement parser + the 11g rule test helpers), `test_server_time_format`.
- [ ] **Step 2:** Run → FAIL.  - [ ] **Step 3:** Implement; run the 11g container check on `changed_patients.sql`.  - [ ] **Step 4:** Run → PASS (all 88 existing tests still pass).  - [ ] **Step 5: Checkpoint.**

### Task 2.3: Attachments source (client drop + metadata.csv)
**Files:** Create `oregon_sync/agent/sources/attachments.py`; Test `oregon_sync/agent/tests/test_attachments.py`
**Interfaces (produces):**
- `COLUMNS` = the 15 columns of `dist/Oregon_document_metadata_template.csv` (`PM_PATIENT_ID … FILE_NAME, FILE_PATH`); `REQUIRED = ("PM_PATIENT_ID", "PATIENT_LAST_NAME", "PATIENT_DOB", "DOCUMENT_ID", "DOCUMENT_TYPE", "DOCUMENT_DATE", "FILE_NAME", "FILE_PATH")`
- `@dataclass(frozen=True) DocRow(row: int, document_id: str, pm_patient_id: str, path: Path)`; `@dataclass(frozen=True) Reject(row: int, document_id: str, reason: str)`; `@dataclass(frozen=True) Manifest(sha256: str, rows: tuple[DocRow, ...], rejects: tuple[Reject, ...])`
- `read_manifest(csv_path: Path, root: Path) -> Manifest` - rules in order: required blank; id like `^\d+(\.\d+)?[eE]\+\d+$` → `ID_SCIENTIFIC_NOTATION`; duplicate DOCUMENT_ID (later row); absolute/UNC/escaping path → `PATH_OUTSIDE_ROOT` (file never opened); basename ≠ FILE_NAME → `NAME_PATH_MISMATCH`; missing → `FILE_MISSING`; empty → `FILE_EMPTY`; > 5 GB → `FILE_TOO_LARGE`. `utf-8-sig`; decode error → `ManifestError("NOT_UTF8")`; missing columns → `ManifestError("MISSING_COLUMNS")`.
- `rows_for(manifest: Manifest, pm_patient_ids: set[str]) -> list[DocRow]`
- [ ] **Step 1: Failing tests:** `test_valid_rows_and_digest`, `test_excel_scientific_id_rejected`, `test_path_outside_root_rejected_and_never_opened` (parametrised `..\..\x.pdf`, `C:\Windows\win.ini`, `\\server\share\x.pdf`), `test_duplicate_document_id`, `test_name_path_mismatch`, `test_missing_and_empty_file`, `test_rows_for_filters_by_patient`.
- [ ] **Step 2:** Run → FAIL.  - [ ] **Step 3:** Implement.  - [ ] **Step 4:** Run → PASS.  - [ ] **Step 5: Checkpoint.**

### Task 2.4: Command handlers + agent CLI + install package
**Files:** Create `oregon_sync/agent/{handlers,config,main}.py`, `oregon_sync/agent/requirements.txt`, `oregon_sync/agent/agent_config.example.json`, `oregon_sync/build_agent_bundle.py`; Test `oregon_sync/agent/tests/test_handlers.py`, `test_main.py`, `test_bundle.py`
**Interfaces (produces):**
- `@dataclass AgentContext(client: str, pm: PmSource, ehr: EhrSource, attachments_root: Path | None, manifest_file: Path | None, uploader: Uploader, work_dir: Path, window: tuple[time, time], now: Callable[[], datetime])`
- `REGISTRY: dict[str, Handler]` with one handler per `KINDS` entry. Params and results:
  - `ping` → counts `{"agent_version": 1, "free_gb": n}`
  - `list_patients` → uploads `patients.csv.gz` (`patient_profile_id, patient_id, included`) to `keys.part_key(..., "control", "patients.csv.gz")`; counts `{"patients", "included"}`
  - `snapshot_pm` → one artifact per table (`keys.snapshot_key`); counts rows per table
  - `snapshot_ehr_mark` → `data={"ehr_watermark": server_time()}`
  - `changed_ehr` params `{"since": iso}` → `data={"pm_patient_ids": [...], "ehr_watermark": iso}` (>5,000 ids → uploaded as artifact instead)
  - `extract_pm` params `{"batch_id": str, "patient_profile_ids": [int, ...]}` (≤ 500) → artifacts per PM table + reference tables on the run's first batch
  - `extract_ehr` params `{"batch_id": str, "pm_patient_ids": [str, ...], "segments": [...]}` → artifacts per segment
  - `extract_attachments` params `{"batch_id": str, "pm_patient_ids": [...], "manifest_sha256": str}` → uploads each file to `keys.document_key`, plus `attachments.csv.gz` (metadata rows of the batch + `s3_key`, `sha256`); items per document (`uploaded | rejected | failed`, reason); manifest digest mismatch → `failed` `MANIFEST_CHANGED`; locked file → item `FILE_LOCKED`, batch continues
  - Phase 1 extract commands outside `window` → `failed` `OUTSIDE_WINDOW` (controller re-sends later); params `{"phase": "delta"}` bypass the window
  - Local work files deleted after upload (always, `try/finally`).
- `config.load_config(path) -> AgentConfig` (`client, region, bucket, command_queue_url, result_queue_url, pm_server, pm_database, pm_user, ehr_tns_alias, attachments_root, manifest_file, window`) - rejects keys containing `secret|password|key_id`
- `main(argv) -> int` sub-commands: `set-secret {aws|pm|ehr}` (getpass → keyring service `oregon-sync-agent`), `check` (AWS queue attributes, PM `assert_read_only`, EHR 1-row read; PASS/FAIL lines only), `run`
- Bundle: `dist/oregon_sync_agent/` + zip with `setup.cmd`, `1_set_secrets.cmd`, `2_check.cmd`, `3_install_task.cmd` (`schtasks /Create /TN "Oregon Sync Agent" /SC ONLOGON /TR "<pythonw> <app>\main.py run" /F`), `4_stop.cmd` (creates `%LOCALAPPDATA%\oregon_sync\STOP`), README, MANIFEST sha256 (copy `ehr_bridge/build_bundle.py` approach; CRLF `.cmd`)
- [ ] **Step 1: Failing tests:** `test_extract_pm_uploads_one_artifact_per_table`, `test_locked_attachment_fails_row_batch_continues`, `test_outside_window_refused_for_migration_allowed_for_delta`, `test_work_files_deleted_even_on_failure`, `test_changed_ehr_large_list_goes_to_artifact`, `test_config_rejects_secret_keys`, `test_set_secret_uses_keyring_prints_nothing_secret`, `test_bundle_contains_cmds_with_crlf_and_manifest`.
- [ ] **Step 2:** Run → FAIL.  - [ ] **Step 3:** Implement.  - [ ] **Step 4:** Run → PASS; build bundle.  - [ ] **Step 5: Checkpoint. Stop: installing on ONA0067 needs the user's go-ahead.**

## M3 - AWS infrastructure (ready to deploy, not deployed)

### Task 3.1: CloudFormation stack + deployer policy
**Files:** Create `aws/sync-stack.yaml`, `aws/tests/test_sync_stack.py`; Modify `aws/deploy.ps1` (`deploy-sync`, `sync-status`, `teardown-sync`), `aws/deployer-policy.json`, `aws/README.md`
**Interfaces (produces):** stack `slh-migration-oregano-sync`; outputs `CommandQueueUrl`, `ResultQueueUrl`, `StateTableName`, `AgentPolicyArn`, `EcrRepositoryUri`, `TaskRoleArn`, `ServiceName`, `LogGroupName`. Parameters `Client`, `Bucket`, `ClusterArn`, `SubnetIds`, `SecurityGroupId`, `BoxInstanceId`, `Owner`, `ExpiresOn`.
Resources:
- SQS `…-sync-commands` / `…-sync-results` (visibility 900 s, retention 4 days, `SqsManagedSseEnabled`, DLQ after 5 receives)
- DynamoDB `…-sync-state` (on-demand, PK `pk` / SK `sk` strings, PITR on, SSE)
- Agent managed policy: exactly `sqs:ReceiveMessage, sqs:DeleteMessage, sqs:ChangeMessageVisibility, sqs:GetQueueAttributes` (commands), `sqs:SendMessage` (results), `s3:PutObject, s3:AbortMultipartUpload` on `${Bucket}/${Client}/sync/*`
- Task role: SQS send commands / receive+delete results; DynamoDB CRUD on the table; S3 Get/Put/List (prefix-conditioned) on `${Client}/sync/*` and `${Client}/athena-loads/*`; `ssm:SendCommand` + `ssm:GetCommandInvocation` on `BoxInstanceId` and `AWS-RunShellScript`; `ec2:StartInstances`/`StopInstances`/`DescribeInstances` on the box (tag-conditioned `Workload=data-migration`); `secretsmanager:GetSecretValue` on the box's sa secret (the ETL runs sqlcmd on the box)
- ECR repo (scan on push, keep 10), log group 90 days, Fargate task def 1 vCPU / 2 GB, `readonlyRootFilesystem`, service desired count 0
- Tags per `aws/README.md`
- `deployer-policy.json` additions for an AWS admin to apply: SQS create/delete/set/get/tag on `slh-migration-*`; DynamoDB `CreateTable|DeleteTable|DescribeTable|UpdateTable|UpdateContinuousBackups|TagResource` on `table/slh-migration-*`; IAM `CreatePolicy|DeletePolicy|GetPolicy|CreatePolicyVersion|DeletePolicyVersion|ListPolicyVersions` on `policy/slh-migration-*`; ECR repository actions on `slh-migration-*`; Logs on `/slh-migration/*`; ECS `RegisterTaskDefinition|DeregisterTaskDefinition|CreateService|UpdateService|DeleteService|DescribeServices|RunTask|DescribeTasks`; `iam:PassRole` to `ecs-tasks.amazonaws.com` for `slh-migration-*-sync-*` roles
- [ ] **Step 1: Failing tests:** `test_agent_policy_write_only_prefix_scoped` (exact action set; no `s3:GetObject`), `test_queues_encrypted_with_dlq`, `test_state_table_pitr_and_sse`, `test_task_role_ssm_limited_to_box`, `test_every_resource_tagged_phi_and_workload`, `test_service_desired_zero_rootfs_readonly`, `test_deployer_additions_only_on_slh_migration_names`.
- [ ] **Step 2:** Run → FAIL.  - [ ] **Step 3:** Implement; `aws cloudformation validate-template` (read-only).  - [ ] **Step 4:** Run → PASS.  - [ ] **Step 5: Checkpoint. Stop: deploy needs the user's go-ahead; the user (AWS admin) applies the deployer-policy additions and creates IAM user `slh-migration-oregano-sync-agent` - hand them the exact JSON + steps.**

## M4 - Controller core (ECS)

**Layout:** `oregon_sync/controller/{state,planner,verify,box,main}.py`, `oregon_sync/controller/Dockerfile`, tests in `oregon_sync/controller/tests/`.

### Task 4.1: State store (DynamoDB)
**Interfaces (produces):**
- Items: `RUN#<run_id>` / `META` (`phase` `migration|delta`, `status` `planning|extracting|loading|building|awaiting_approval|delivered|empty|agent_unavailable|failed`, `load_id`, `started_at`); `RUN#<run_id>` / `BATCH#<batch_id>` (`patient_profile_ids`, `steps` map `pm|ehr|attachments` → `planned|sent|uploaded|verified|failed`, `attempts`, `command_ids`); `PATIENT#<patient_profile_id>` / `STATE` (`pm_patient_id`, `last_run_id`, `last_load_id`, `status` `pending|extracted|loaded|excluded`); `MARK#ehr` / `STATE` (`watermark`); `MARK#pm` / `STATE` (`snapshot_run_id`); `LOAD#<load_id>` / `META` (`status`, `files` map name → rows, `approved_by`, `approved_at`)
- `class StateStore(table)`: `get_run(run_id) -> Run`, `put_run(run: Run, expected_version: int | None) -> None` (conditional on `version`, raises `StaleState`), `batches(run_id) -> list[Batch]`, `put_batch(batch: Batch, expected_version: int | None)`, `set_patients(items: Iterable[PatientState])` (batch write, 25 per call, retries unprocessed), `get_mark(name) -> str | None`, `set_mark(name, value, expected: str | None)`, `next_load_id() -> str` (atomic counter item `COUNTER#load`)
- Dataclasses `Run`, `Batch`, `PatientState`, `Load` with the fields above + `version: int`
- **Tests:** `test_conditional_put_rejects_stale_version`, `test_batch_write_retries_unprocessed_items`, `test_next_load_id_monotonic` (Stubber).

### Task 4.2: Planner, verification, result handling
**Interfaces (produces):**
- `planner.BATCH_SIZE = 500`, `MAX_IN_FLIGHT = 3`, `RESEND_AFTER_S = 3600`, `MAX_ATTEMPTS = 3`
- `planner.plan_batches(run_id: str, patient_ids: Sequence[int], size: int = BATCH_SIZE) -> list[Batch]` (batch ids `B0001`…)
- `planner.next_commands(run: Run, batches: list[Batch], now: float, new_id: Callable[[], str]) -> list[Command]` - per batch sends `extract_pm`, `extract_ehr`, `extract_attachments` (attachments only if a manifest is registered for the run); re-sends a `sent` step older than `RESEND_AFTER_S` with the **same** command id; step → `failed` at `MAX_ATTEMPTS`; delta runs add `{"phase": "delta"}`
- `verify.verify_artifact(s3, bucket, a: Artifact) -> str` → `verified | missing | mismatch` (`head_object(..., ChecksumMode="ENABLED")`; size and `ChecksumSHA256` or `Metadata["sha256"]`)
- `main.apply_result(run, batches, result, verify) -> tuple[Run, list[Batch]]` - marks the batch step `verified` only if **every** artifact verified; `OUTSIDE_WINDOW` → step back to `planned` without counting an attempt
- **Tests:** `test_plan_batches_covers_each_patient_once`, `test_next_commands_caps_in_flight_and_resends_same_id`, `test_step_failed_after_max_attempts`, `test_outside_window_does_not_burn_attempt`, `test_one_bad_artifact_keeps_step_unverified`.

### Task 4.3: Controller loop, agent liveness, Docker image
**Interfaces (produces):**
- CLI `python -m oregon_sync.controller.main`:
  - `start-run --phase migration [--manifest-sha256 X]` → creates run, sends `ping`, `list_patients`, `snapshot_pm`, `snapshot_ehr_mark`
  - `run` → service loop: receive results (20 s long poll) → apply → persist → send next commands → when all batches verified hand to the loader (M5) → load builder (M5/M6); in `delta` mode also the scheduler (M6)
  - `status [--run R]` → counts only
  - `approve-load L00N --by <name>` → copies files to `.../athena-loads/L00N/approved/`, sets `LOAD#` status `approved`
- Liveness: no result for `AGENT_SILENT_S = 7200` while commands are outstanding → run status `agent_unavailable`, watermarks untouched, exit code 3 (service restarts; next cycle resumes)
- Dockerfile: `python:3.12-slim`, non-root, copies `oregon_sync/common` + `oregon_sync/controller`, `ENTRYPOINT ["python", "-m", "oregon_sync.controller.main"]`
- **Tests:** `test_start_run_sends_bootstrap_commands`, `test_agent_silent_marks_unavailable_and_keeps_watermark` (Review Focus 5), `test_approve_load_copies_only_that_load`, `test_status_prints_counts_only`.
- Each of 4.1-4.3: Steps 1 failing tests → 2 run FAIL → 3 implement → 4 run PASS (+ `docker build` for 4.3) → 5 Checkpoint.

## M5 - Staging, ETL and Phase 1 load builder

### Task 5.1: Staging database and loader on the box
**Files:** Create `etl/sql/stage/00_stage_init.sql` (database `oregano_stage`: one table per `PM_TABLES` + `PM_REFERENCE` with **the same names and columns as athenaPractice** so `10_src_views.sql` works with `SRC_DB=oregano_stage`; schema `ehr` with one table per S00-S10 output; schema `stage` with `appt_clinical_link`, `out_row_hash`, `batch_log`), `oregon_sync/controller/box.py`; Test `oregon_sync/controller/tests/test_box.py`, `etl/tests/test_stage_schema.py`
**Interfaces (produces):**
- `class Box(aws: AwsFacade-like, instance_id: str)`: `ensure_running() -> None` (start + wait for SSM, like the 2026-11-23 runs), `load_batch(run_id: str, batch_id: str, s3_prefix: str) -> dict[str, int]` (SSM script: `aws s3 cp` the batch to `/data/sync/<run>/<batch>/`, then per table: `DELETE` rows of the batch's patients, `BULK INSERT` from the CSV inside one transaction; returns rows per table), `run_etl(src_db: str, from_step: str = "10") -> int` (runs `etl/run_etl.py` steps on the box with config `src_db` override; returns run id), `stop_if_idle() -> None`
- `etl/run_etl.py`: add `--src-db` override (default from config `"athenapm_oregano"`) - no rule changes
- Column type drift guard: `00_stage_init.sql` generated by `oregon_sync/controller/build_stage_schema.py` from the PM dictionary stubs used in the Docker checks + `etl/meta/emr_dictionary/columns.csv` for EHR outputs (`--check` mode tested)
- **Tests:** `test_load_batch_is_delete_then_insert_in_one_transaction` (script text), `test_src_db_override_passed_to_every_step`, `test_stage_schema_has_every_table_and_column_10_src_views_reads` (parse `10_src_views.sql` column references vs generated schema), `test_stage_schema_in_sync`.

### Task 5.2: Appointment ↔ clinical link
**Files:** Create `etl/sql/stage/20_appt_clinical_link.sql`; Test `etl/tests/test_appt_link.py` (docker SQL Server with synthetic rows)
**Interfaces:** fills `stage.appt_clinical_link(appointments_id bigint, segment varchar(4), src_record_id varchar(64), link_rule varchar(20))` with rule `key` (M0 Step 3 result), `same_day` (same patient + date, + location when both present, exactly one candidate appointment), else no row (entry stays patient-level).
- **Tests:** `test_exact_key_wins_over_same_day`, `test_two_appointments_same_day_no_link`, `test_unlinked_entry_kept_patient_level` (count of S01-S09 rows unchanged).

### Task 5.3: Load builder (Phase 1 full load) + `FileSink`
**Files:** Create `oregon_sync/controller/loads.py`, `etl/sql/stage/60_out_row_hash.sql`; Test `oregon_sync/controller/tests/test_loads.py`
**Interfaces (produces):**
- `ATHENA_FILES: dict[str, tuple[str, tuple[str, ...]]]` - file name → (source view/table, key columns): `demographicsmatch` (`out.demographicsmatch`, `Client Record Number 1`), `patientinsurance` (`Client Record Number 1`, `Insurance Type`), `appointment_future` / `appointment_history` (`Appointment ID`* - add the PM `AppointmentsId` as a hidden key column in `xform.appointment` if the athena header has no id; never exported), `encounter_history` (`Encounter ID`), `clientrecordnumber` (`Client Record Number`, `Record Number Category`), one entry per clinical segment (`ehr.s01_problems` … key = `src_record_id`), `documents` (`DOCUMENT_ID`)
- `class AthenaSink(Protocol)`: `deliver(load_id: str, files: dict[str, Path]) -> None`; `class FileSink(AthenaSink)` writes to `s3://…/athena-loads/<load_id>/` (an `ApiSink` is out of scope)
- `build_full_load(box, store, run_id) -> Load` - exports every file (existing `55_export` path), writes `reconciliation.json` (rows per file, included/excluded per rule, patients by status), records `stage.out_row_hash(file, key_hash, row_hash, load_id)` (SHA-256 of the key columns / of the whole row), status `awaiting_approval`
- **Tests:** `test_full_load_records_hash_for_every_exported_row`, `test_reconciliation_counts_balance` (built = exported + excluded), `test_file_sink_writes_under_load_prefix_only`.
- Each of 5.1-5.3: Steps 1-5 as above. **End of M5: Phase 1 works end to end on synthetic data (M7 dry run proves it).**

## M6 - Phase 2 change capture and delta loads

### Task 6.1: PM snapshot diff
**Files:** Create `oregon_sync/controller/deltas.py`; Test `oregon_sync/controller/tests/test_deltas_pm.py`
**Interfaces (produces):** `diff_snapshot(old: Iterable[tuple[str, int, str]], new: Iterable[tuple[str, int, str]]) -> SnapshotDiff` (`added`, `changed`, `deleted`: sets of `(table, pk)`; `patients`: set of PatientProfileIds touched), streaming over two gzip CSVs sorted by pk (sort on the box/agent side, merge-join here - memory O(1))
- **Tests:** `test_added_changed_deleted_detected`, `test_child_row_change_touches_parent_patient` (PatientVisitDiags row → its patient), `test_identical_snapshots_touch_nobody`.

### Task 6.2: EHR watermark + touched-patient set
**Interfaces (produces):** `touched_patients(pm_diff: SnapshotDiff, ehr_ids: list[str], pm_index: Mapping[str, int]) -> set[int]`; `next_watermark(old: str, agent_mark: str) -> str` (never moves backwards); the `changed_ehr` command is sent with `since = old - 1 h`
- **Tests:** `test_watermark_never_moves_backwards`, `test_overlap_does_not_double_send` (Review Focus 4 - entry seen in two overlapping windows appears once in the delta because the output diff dedups by key+hash), `test_obsolete_patient_not_resent_as_new` (Review Focus 1).

### Task 6.3: Delta load builder + scheduler
**Interfaces (produces):**
- `build_delta_load(box, store, run_id) -> Load` - after ETL on `oregano_stage`, per file compare current rows' `(key_hash, row_hash)` with the latest `stage.out_row_hash`: new key → row in delta; same key, different hash → row in delta (update); key gone (appointment deleted in PM) → appointment row with `Appointment Cancel Reason = 'deleted in source'`; patient keys gone → reported, not sent. Clientrecordnumber delta = new patients only, `reconciliation.json` notes *import as insert (no update)*. Empty delta → load status `empty`, nothing delivered.
- Scheduler in `main run --phase delta`: every `SYNC_INTERVAL_HOURS` (env, default 24) or on `sync-now` CLI → `start-run --phase delta` (sends `snapshot_pm`, `changed_ehr`), then the same batch machinery for the touched patients.
- **Tests:** `test_rescheduled_appointment_is_one_update_row` (Review Focus 2), `test_deleted_appointment_sent_as_cancellation` (Review Focus 3), `test_crn_delta_new_patients_only`, `test_empty_delta_not_delivered`, `test_scheduler_runs_at_interval_and_on_demand` (fake clock).
- Each of 6.1-6.3: Steps 1-5.

## M7 - End-to-end proof, reconciliation, runbook

### Task 7.1: Synthetic end-to-end test
**Files:** Create `oregon_sync/tools/make_synthetic_source.py` (writes synthetic PM rows into the local SQL Server container, EHR rows into the Oracle 11g container, and an attachments drop with 1 duplicate id, 1 `1.23E+12` id, 1 missing file); Test `oregon_sync/tests/test_e2e.py` (marked `docker`): agent `run_once` + controller loop wired with in-memory queues and a fake S3; box ETL replaced by running the stage SQL in the local SQL Server container
- **Asserts:** Phase 1 → L001 reconciliation balanced, 3 attachment rejects with the right reasons; then mutate the source (1 new patient, 1 rescheduled appointment, 1 deleted appointment, 1 edited problem) → Phase 2 → L002 contains exactly: 1 new patient (demographics + CRN insert rows), 1 updated appointment, 1 cancellation, 1 problem row; nothing else.

### Task 7.2: Runbook and go-live checklist
**Files:** Create `Plans/oregon-sync-runbook.md` (not code; reviewed by the user)
- Sections: prerequisites (M0 answers, admin steps), deploy stack, push image, install agent on ONA0067, **synthetic dry run on the real infrastructure** (separate run id, synthetic folders), Phase 1 production run (night window), reviewing `reconciliation.json`, `approve-load`, starting Phase 2 schedule, reading deltas, cutover freeze (final `sync-now`, last delta, stop schedule), stopping the agent, key/password rotation, teardown.
- [ ] Final step: full suite green, bundles built, hand the go-live checklist to the user.

---

## Out of scope
- `ApiSink` (athena API) for Phase 2 - the Strategy seam exists; build only if the user asks.
- Delivering files to athena (SFTP/portal) - stays a manual, approved step.
- Monitor-app UI for runs (CLI `status` first).
