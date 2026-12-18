# Oregon migration sync - operator runbook and go-live checklist

For the developer/operator at our company who deploys and runs the sync application (not for the client). Written
2026-11-23, updated against the code on branch `main` after the final-review fix wave (fixes 1-6, minors 7a-7m;
`--help` re-checked then; re-check it after later commits). Every command below was copied from the code or its
`--help`; anything that could not be confirmed in the code says **not confirmed** and is listed in section 12.

> **PHI rules (always).** The S3 files under `<client>/sync/` and `<client>/athena-loads/`, the staging database
> `oregano_stage`, the document drop and the agent's work folder hold PHI. What may be pasted back to developers, chat or
> tickets: **counts, codes, ids of runs/batches/loads, `status` lines, `PASS`/`FAIL` lines, `reconciliation.json`** (counts,
> key names and codes only). Never: rows, file contents, patient names, DOBs, MRNs, PatientIds, note text, screenshots of
> data, the `.env.config` file, access keys or passwords.

**Storage (changed 2026-11-24).** Data lives in `slh-rpa-intg` (testing) and `slh-rpa` (production), in the client folder
`migration/Oregon/` (`sync/`, `extracts/`, `athena-loads/`, `inbound/`). Wherever this runbook writes `oregano/...` as an S3
path, read `migration/Oregon/...`; resource names (stack, queues, table) keep `oregano`. The old bucket
`slh-migration-files-<account>-us-east-1` is kept but no longer written. Settings: `aws/monitor/storage.json` (ETL and
monitor), `deploy.ps1 -Bucket/-S3Folder` (sync stack; `-S3Folder` on `-Action deploy` gives the box access to the folder
in both buckets), `client` + `bucket` in the agent's `agent_config.json`. **Go-live = testing bucket -> production bucket:**
(1) `storage.json` `bucket`, (2) `deploy.ps1 -Action deploy-sync -Client oregano -Bucket slh-rpa`, (3) `bucket` in
`agent_config.json` and restart the agent, (4) copy `inbound/ehr_mrn_crosswalk.csv` and the stage SQL to the production
folder. The agent user's policy (`aws/sync-agent-user-policy.json`) and the boundaries already cover both buckets.

Placeholders: `<bucket>` = `slh-rpa-intg` or `slh-rpa` (see Storage above),
`<cluster-arn>`, `<subnet-a>,<subnet-b>`, `<sg-id>` = the values passed to `deploy-sync`, `<tag>` = an image tag you choose.
The client code is `oregano` (the `-Client` value of `aws/deploy.ps1`); the controller writes under `oregano/`.

---

## 0. Read this first

**What the system is.**
1. An **agent** (Python, `oregon_sync/agent/`) runs in the operator's Windows RDP session on the client machine. It reads
   the PM database (athenaPractice, SQL Server) and the EHR (athenaFlow, Oracle 11g) **read-only**, and the document drop.
2. It only talks outbound to AWS: it long-polls an **SQS command queue**, writes files to **S3** (`oregano/sync/...`, write
   only) and answers on an **SQS result queue** (counts, codes, S3 keys, hashes - no patient data).
3. A **controller** (`oregon_sync/controller/`, ECS Fargate, one task) plans batches of 500 patients, verifies every upload
   (size + SHA-256), keeps state in **DynamoDB**, and loads each batch into the staging database `oregano_stage` on the
   existing migration **box** (SQL Server on EC2) through SSM.
4. The **operator** runs the existing ETL from a workstation against the staging database
   (`python etl\run_etl.py oregano --src-db oregano_stage`) and tells the controller (`etl-done --etl-run N`).
5. The controller then builds an athena **load** (`L001`, `L002`, ...) under `oregano/athena-loads/<load>/` with a
   `reconciliation.json`, and waits for **`approve-load`** (or `reject-load`).
6. **Phase 1** = one migration load (all patients). **Phase 2** = delta loads every `SYNC_INTERVAL_HOURS` (default 24) or
   on `sync-now`: only patients changed in PM (row-fingerprint snapshot diff), changed in the EHR (watermark) or new, and
   only new/changed athena rows.
7. Approved files land in `<load>/approved/`; delivering them to athena is a **manual step outside the app**.

**Identifiers in transit.** Patient identifiers travel inside SQS command bodies (PM PatientProfileIds / PatientIds) and SSM
command text (PatientProfileIds) by design; the queues are encrypted and TLS-only; nothing is logged. Results carry counts,
codes, keys and hashes.

**Honest status.** About 1,500 unit and in-memory tests pass, including two end-to-end tests over in-memory fakes
(`oregon_sync/controller/tests/test_phase2_e2e.py`, `oregon_sync/tests/test_e2e.py` - the latter emits every S00-S09
output with the signed-off headers). No real system was available while building:

| Component | Proven by tests here | NEVER executed against the real thing |
|---|---|---|
| Agent PM SQL (`oregon_sync/agent/sources/pm.py`, `oregon_sync/agent/sql/pm/`) | statement text, binds, file format, fingerprints (fake cursor) | any SQL Server; the docker tests (`test_pm_source_docker.py`) never ran |
| Agent EHR SQL incl. `oregon_sync/agent/sql/ehr/changed_patients.sql` | statement parsing, 11g syntax rules, one bind (fake DB) | Oracle 11g: no parse check, no `EXPLAIN PLAN`, no run |
| Staging load on the box (`box.py`, `stage_schema.py`, `etl/sql/stage/00_stage_init.sql`) | generated script/SQL text, row-count markers, error codes | SQL Server on Linux: `BULK INSERT` with `CODEPAGE='RAW'` + UTF-8 collation, file access by the `mssql` account, `TRY_CONVERT` styles, python 3.10 on the box, SSM |
| Link SQL `etl/sql/stage/20_appt_clinical_link.sql` | read as text twice; docker test exists (`etl/tests/test_appt_link.py`) | never run (docker test skipped) |
| ETL `--src-db oregano_stage` | `etl/tests` | never run against the staging database |
| CloudFormation stack `aws/sync-stack.yaml` + IAM (`deployer-policy.json` `Sync*` incl. `SyncLogRead`, `SyncEcrLogin`, `SyncEcrPushImage`, `sync-boundary-policy.json`, `sync-agent-boundary-policy.json`) | static template/policy tests (`aws/tests`) | `validate-template` never run; never deployed |
| `aws/deploy.ps1 -Action sync-run` (one-off controller sub-commands), `aws logs tail`, the ECR push | PowerShell parser check, static tests | never executed |
| Controller Docker image (`oregon_sync/controller/Dockerfile`) | Dockerfile text test | `docker build` never run |
| Agent bundle, `setup.cmd`, scheduled task / Run-key fallback | bundle contents test | never run on Windows / the client machine |
| `pip install` of `oregon_sync/agent/requirements.txt` on Python 3.15 | wheels resolved with `pip download` (2026-11-23) | never installed |
| SQS / S3 / DynamoDB / SSM / ECS calls | botocore Stubber and in-memory fakes | never called |
| Synthetic container end-to-end test (`oregon_sync/tests/test_e2e.py::test_e2e_against_containers`) | the same scenario passes on in-memory stand-ins | never run (needs Docker) |

**Therefore the first production use is a staged rollout:** deploy, then a synthetic dry run (section 6), then a Phase 1
night with the first-run checks of section 9 ticked one by one, then Phase 2. Stop at the first unexplained failure.

---

## 1. Open decisions for the project owner

Each line: the options, the recommendation recorded in the build ledger, and what waits for the decision.

| # | Decision | Options | Recommendation (ledger) | Blocked until decided |
|---|---|---|---|---|
| D-1 | Populate `Appointment Record Number 1` with the PM `AppointmentsId` in `etl/sql/50_out_views.sql` (needs an athena appointment record-number category) | populate / leave empty | populate (open user decision since M5) | **DEADLINE: before the Phase 1 production run** (L001) - see below |
| D-2 | Scope: is PM database `Neurology` the ONLY PM database in scope, and was the database the M0 probe saw (`Neurology`, expected `athenapm_oregano`) the restored copy or the live PM? | one database / several | proceed with ONE database (ruling, asked twice, unanswered). Several databases would need a database prefix in patient/appointment ids (keys, staging, state) | the Phase 1 production run; the agent's `pm_database` value |
| D-3 | EHR segment S10 (document text and audit trail, per-document queries) | build S10 support / leave out | open follow-up; the agent extracts S00-S09 only | document note text in loads |
| D-4 | Clinical link date for S01-S05 | through the note the entry was entered in (S09 document date/department) / database create date | through the note (my call, flagged to the user; implemented in `20_appt_clinical_link.sql`) | confirmation only |
| D-5 | PM connection encryption | TLS (`pm_cafile` + `pyOpenSSL` + the client DBA's CA PEM) / unencrypted (`pm_allow_unencrypted: true`) | the user accepted unencrypted "for now"; the M0 findings recommend TLS because the data is PHI. Revisit before the Phase 1 production run | the production run if TLS is wanted (pyOpenSSL is not in `requirements.txt`) |
| D-6 | Deleted clinical entries in deltas | accept (additions and changes only) / build detection | accepted limitation (`clinical: additions and changes only` in every delta's `reconciliation.json`) | nothing; an EHR entry deleted after the migration stays in athena |
| D-7 | Agent credentials in `%LOCALAPPDATA%\oregon_sync\.env.config` (user decision 2026-11-23, replaces Windows Credential Manager) | keep / move to a vault | keep (user decision); the file is user-only by `icacls`, never in the bundle or S3 | nothing |
| D-8 | Pre-existing escalation path in the older EC2 statements of the deployer policy (`IamRoleAndProfileByNamePattern` + `iam:PassRole` to EC2 + `ec2:RunInstances` + `ssm:SendCommand`) | give them the same boundary treatment / accept | follow-up for the AWS account admin (out of scope of the sync work) | nothing in the app; account security |
| D-9 | Import mode of a delta `clientrecordnumber.csv` (NEW keys only; the migration load sends the full file) | INSERT mode / update-replace mode | INSERT mode only (ruling): an update/replace import of the partial file would blank every other patient's numbers | the first delta CRN import: confirm the mode with athena; until confirmed the delta CRN file is not imported |

**D-1 in detail (what the code does at HEAD).** Appointment deltas work only if `Appointment Record Number 1` carries the
PM appointment id **from the migration load (L001) onwards**. Rules (`delta_loads._Delta.appointments`, tested):
- A file that cannot be compared safely is **never absorbed**: its baseline manifest and `_state/` copy are carried
  forward unchanged and its changes stay **pending** (deferred, not lost).
- Empty column (today's ETL): the files fall back to the composite key (`Client Record Number, Appointment Date, Start
  Time, Provider Name, Department`). Every delta reports `appointments: not diffed - unsafe key (baseline carried forward;
  ...)`; `status` and `approve-load` print `warning: appointments not diffed - changes pending until Appointment Record
  Number 1 carries the PM appointment id`. Such a delta is **approvable without any override** (it is balanced when the
  rest balances). A cycle whose only changes are appointments ends **`empty`** - nothing is delivered.
- Column populated after L001: the key kind differs from the baseline's, so appointments are `key changed since baseline`:
  refused (load not balanced) and carried. Getting out needs a **decision about re-sending the appointments** - nothing
  automates it, and `start-run` refuses a second migration (`MIGRATION_DONE`).
- A **repeated** appointment id also keeps appointments pending, with its own warning. Only in the current export
  (`warning: appointments not diffed - a repeated Appointment Record Number 1: changes pending until it is fixed at the
  source or the appointments are re-migrated`): fix it at the source. Already in the **baseline** (`... a repeated
  Appointment Record Number 1 in the baseline: carried into every later load, a source fix cannot clear it; needs a
  re-migration of the appointments`): the baseline is carried into every later load, so only a re-migration of the
  appointments clears it.
So: **decide D-1 before the Phase 1 production run**, and if "populate", change the ETL before L001 is built.

---

## 2. Prerequisites

### 2.1 Answers still pending from M0 (`Plans/2026-11-23-oregon-sync-M0-findings.md`)
- PM server, port, database name and read-only login as seen from the client machine (the user said they come in a JSON
  config); the extraction window (default `19:00-06:00` local).
- D-1, D-2 and D-5 above.
- A green `--pm` preflight (2.3).

### 2.2 AWS admin steps, in this order (an AWS administrator, once; `aws/README.md` "Admin steps")
1. Create the boundary managed policy **`slh-migration-sync-boundary`** from `aws/sync-boundary-policy.json`
   (`aws iam create-policy --policy-name slh-migration-sync-boundary --policy-document file://sync-boundary-policy.json`).
   **Before** step 2; the deployer may not create or edit it.
2. Apply the `Sync*` statements of **`aws/deployer-policy.json`** to the policy of `slh-migration-deployer`.
3. Confirm no existing IAM role name contains `-sync-` other than the sync stack's own (the Deny guard
   `SyncDenyUnboundedRoleAuthoring` would hit it) and that the box instance carries the tag `Workload=data-migration`
   (section 9, checks A-2/A-3).
4. Deploy the stack (section 3), then read **`AgentPolicyArn`** from `.\deploy.ps1 -Action sync-status -Client oregano`.
5. Create managed policy **`slh-migration-sync-agent-boundary`** from `aws/sync-agent-boundary-policy.json`, create IAM
   user **`slh-migration-oregano-sync-agent`** (no console access), set that boundary on the user, attach
   `AgentPolicyArn` and nothing else.
6. Create **one** access key for that user and hand it to the operator for the agent's `.env.config`. Never commit it,
   paste it in chat or e-mail it.
7. Step 2 includes the operator statements the deployer profile needs to run the controller: `SyncLogRead`
   (`logs:GetLogEvents`, `FilterLogEvents`, `DescribeLogStreams` on `/slh-migration/*`), `SyncEcrLogin`
   (`ecr:GetAuthorizationToken`), `SyncEcrPushImage` (push to `slh-migration-*` repositories) and the existing
   `SyncEcsRunTaskInClusters` / `SyncPassRoleToEcsTasksOnly` used by `deploy.ps1 -Action sync-run`. If the deployer
   policy was applied before commit `3167217`, apply it again.

### 2.3 The `--pm` preflight on the client machine
From the folder holding `ehr_bridge/` (the earlier preflight package), after the D-5 decision:
```
py -m pip install --user -r requirements.txt
python preflight.py --skip-db --pm --pm-server <server> --pm-database <database> --pm-user <login> --pm-allow-unencrypted
```
(or `--pm-cafile <ca.pem>` instead of `--pm-allow-unencrypted` for TLS). The password is prompted, never on the command
line. Paste back the saved report (PASS/FAIL lines only). Known quirk: the encryption line reports FAIL even with
`--pm-allow-unencrypted` (ledger, Task 0.1 deferred minor) - read it as "unencrypted, as allowed".

### 2.4 Client machine facts to confirm
- Outbound HTTPS to `pypi.org` and `files.pythonhosted.org` once (for `setup.cmd`) and to `sqs.us-east-1.amazonaws.com`
  and `s3.us-east-1.amazonaws.com` always (the earlier preflight checks these hosts).
- Python 3.15 with the `py` launcher, per-user installs allowed.
- A short, plain bundle path such as `C:\oregon_sync_agent`: no spaces and none of `& | < > ^` (the Run-key fallback
  breaks on them).
- The Oracle client the EHR already uses (thick mode: python-oracledb thin mode cannot talk to 11g; the runner falls back
  to `C:\CENTRI~1\Oracle\bin`) and a `tnsnames.ora` holding the TNS alias (`TNS_ADMIN` or `C:\...\Oracle\network\admin`).

---

## 3. Deploy the stack (never run yet)

From `aws\` on the workstation, with the CLI profile `slh-migration-deployer`:
```powershell
aws cloudformation validate-template --template-body file://sync-stack.yaml --profile slh-migration-deployer --region us-east-1
.\deploy.ps1 -Action deploy-sync -Client oregano -Owner "<team>" -ExpiresOn 2027-01-31 `
             -ClusterArn <cluster-arn> -SubnetIds <subnet-a>,<subnet-b> -SecurityGroupId <sg-id>
.\deploy.ps1 -Action sync-status -Client oregano        # outputs, queue depths, service desired/running
```
On create, `deploy-sync` reads the box instance id from the box stack
`slh-migration-oregano-athenapm-to-athenaone` unless `-BoxInstanceId` is given; later runs keep previous parameter values.
It only deploys the stack. The controller task has no Secrets Manager access (the box reads its own sa password) and needs
outbound HTTPS only (it reaches the box through SSM, never on port 1433).

**Created:** queues `slh-migration-oregano-sync-commands` / `-results` (+ `-dlq`, after 5 receives), DynamoDB table
`slh-migration-oregano-sync-state` (PITR, deletion protection, retained on delete), the agent managed policy, the task and
execution roles (with the permissions boundary), ECR repository `slh-migration-oregano-sync-controller`, log group
`/slh-migration/oregano-sync/controller` (90 days), task definition and ECS service (`DesiredCount: 0`).

**Not created:** the agent IAM user and key (2.2), the controller image (section 4), a running service, the staging
database (`00_stage_init.sql`, section 7.2).

**First-deploy checks:** `sync-status` lists `CommandQueueUrl`, `ResultQueueUrl`, `StateTableName`, `AgentPolicyArn`,
`EcrRepositoryUri`, `TaskRoleArn`, `ExecutionRoleArn`, `ServiceName`, `LogGroupName`; four queue depths print; the service
line shows `desired=0 running=0`. If the deploy rolls back, read the stack events (IAM / handler permissions were the
expected first-deploy risk) and paste back the event reasons only.

---

## 4. Build and push the controller image, start the service (never run yet)

From the repo root (the build context; `.dockerignore` keeps tests, data and secrets out), with the deployer profile
(`SyncEcrLogin` / `SyncEcrPushImage`), as `aws/README.md` "Operating the controller" shows:
```powershell
aws ecr get-login-password --profile slh-migration-deployer |
  docker login --username AWS --password-stdin <account>.dkr.ecr.us-east-1.amazonaws.com
docker build -f oregon_sync/controller/Dockerfile -t <EcrRepositoryUri>:<tag> .
docker push <EcrRepositoryUri>:<tag>
.\deploy.ps1 -Action deploy-sync -Client oregano -ImageTag <tag>        # task definition now points at <tag>
aws ecs update-service --cluster <cluster-arn> --service slh-migration-oregano-sync-controller --desired-count 1 `
    --profile slh-migration-deployer --region us-east-1
.\deploy.ps1 -Action sync-status -Client oregano                         # desired=1 running=1
```
Use an explicit, never reused `<tag>` (the stack default is `latest` on a mutable repository - ledger minor): always
deploy with an explicit `-ImageTag`; with `latest`, one-off tasks and the service can run different code. Before the first
run, a one-off task running `status` must succeed and `/tmp` must be writable in the container (check B-2). The
`SYNC_*` environment (`SYNC_CLIENT`, `SYNC_BUCKET`, `SYNC_COMMAND_QUEUE_URL`, `SYNC_RESULT_QUEUE_URL`, `SYNC_STATE_TABLE`,
`SYNC_BOX_INSTANCE_ID`, `SYNC_INTERVAL_HOURS`, `AWS_REGION`) comes from the task definition; nothing is configured by hand.
`SYNC_INTERVAL_HOURS` is the stack parameter `SyncIntervalHours` (default 24, 1..168; `deploy-sync -SyncIntervalHours N`);
`pause-schedule` stops interval cycles (section 8).

**Running a controller sub-command** (`start-run`, `status`, `etl-done`, `approve-load`, ...): `deploy.ps1 -Action
sync-run` starts a one-off Fargate task of the service's task definition with a command override (cluster from the stack,
task definition and network from the service), prints the task ARN and the log command, waits (bounded, about 10 min)
for the task to stop and prints its exit code (a non-zero exit, a `run-task` failure or no task throws). The sub-command
`run` is refused (the service already runs the loop); `approve-load`, `reject-load` and `fail-run` ask to type the stack
name first, as `teardown-sync` does. **Never executed.** Written below as `controller <sub-command>`:
```powershell
.\deploy.ps1 -Action sync-run -Client oregano -Command "status"
.\deploy.ps1 -Action sync-run -Client oregano -Command 'approve-load L001 --by "Ops Reviewer"'
aws logs tail /slh-migration/oregano-sync/controller --since 1h --follow --profile slh-migration-deployer
```
The output of a one-off task is in stream `controller/controller/<task id>` (add `--log-stream-names
controller/controller/<task id>` to `aws logs tail`). `-Command` accepts only `[A-Za-z0-9 ._@"=-]` characters (enough for
every sub-command and its flags). Exit codes of every sub-command: section 11. While a one-off task runs, the service keeps
running; `start-run` and the operator commands use conditional writes, so they are safe next to the loop.

**Do not deploy (or update the service) while a run is `loading` or `building`**: the current batch load or load build
restarts from its start (restart-safe, but slow).

---

## 5. Install the agent on the client machine

1. Build the bundle on the workstation: `py -m oregon_sync.build_agent_bundle` -> `dist/oregon_sync_agent/` and
   `dist/oregon_sync_agent_<date>.zip` (code, queries and templates only; `MANIFEST.txt` holds a SHA-256 per file).
2. Copy the zip to the client machine, unpack to `C:\oregon_sync_agent` (short plain path, 2.4).
3. Double-click **`setup.cmd`**: `py -m pip install --user ... -r requirements.txt`, then an import check prints
   `OK - packages installed`. A failure says `Setup FAILED - send the messages above`.
4. Copy `agent_config.example.json` to **`agent_config.json`** in the bundle folder and fill it in:

| Key | Required | Meaning |
|---|---|---|
| `client` | yes | first component of every S3 key: `oregano` |
| `region` | yes | `us-east-1` |
| `bucket` | yes | `<bucket>` |
| `command_queue_url`, `result_queue_url` | yes | stack outputs `CommandQueueUrl`, `ResultQueueUrl` |
| `pm_server`, `pm_port` (default 1433), `pm_database` | yes (port optional) | the PM connection from 2.1 (D-2). `pm_server` is a host name: for a named instance give the instance's port, not `SERVER\INSTANCE` |
| `pm_user` | one of the two | SQL Server login name; its password is `PM_PASSWORD` in the secrets file |
| `pm_windows_auth` | one of the two | `true` = log in to PM as the Windows account that runs the agent (the PM server uses Windows Authentication). No `pm_user`, and `PM_PASSWORD` stays empty. The read-only check then applies to that Windows account |
| `pm_allow_unencrypted` | one of the two | `true` = log in without TLS (D-5) |
| `pm_cafile` | one of the two | CA PEM path = TLS; needs the `pyOpenSSL` package, else the agent refuses with `PM_TLS_UNAVAILABLE` |
| `ehr_tns_alias` | yes | the TNS alias of the EHR in `tnsnames.ora` (the example value is the signed-off runner's) |
| `attachments_root` | optional | the document drop folder (needed for the attachments step) |
| `manifest_file` | optional | the drop's `metadata.csv` (needed for the attachments step) |
| `window` | optional | extraction window `HH:MM-HH:MM` local, may span midnight, default `19:00-06:00` |
| `work_dir` | optional | temp work folder, default `%LOCALAPPDATA%\oregon_sync\work` (must be local, not a `\\tsclient` path) |

   Any other key, or a key containing `secret`, `password` or `key_id`, is refused. With neither `pm_cafile` nor
   `pm_allow_unencrypted` the agent refuses with `PM_ENCRYPTION_NOT_CONFIGURED`. The EHR login name is fixed in the
   runner (`ONASMARTLINKS`); it is not a config key.
5. Double-click **`1_set_secrets.cmd`**: creates `%LOCALAPPDATA%\oregon_sync\.env.config` (readable by the current user
   only) and opens it in Notepad. Fill in `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `PM_PASSWORD`, `EHR_PASSWORD`.
6. Double-click **`2_check.cmd`** (`py -m oregon_sync.agent.main check --config ...`); run it on the client machine before
   the first start (the bundle installed in the short plain path of step 2). One line per check:

| Line | PASS means | Typical FAIL codes and the fix |
|---|---|---|
| `config` | `agent_config.json` valid | `CONFIG_MISSING`, `CONFIG_UNREADABLE`, `CONFIG_INVALID_JSON`, `CONFIG_SECRET_KEY <key>`, `CONFIG_UNKNOWN_KEY <key>`, `CONFIG_MISSING_KEY <key>`, `CONFIG_BAD_VALUE <key>`, `PM_ENCRYPTION_NOT_CONFIGURED` |
| `secrets` | `.env.config` has the four values | `SECRETS_FILE_MISSING`, `SECRETS_UNREADABLE`, `SECRETS_BAD_LINE line <n>`, `SECRETS_UNKNOWN_KEY line <n>`, `SECRETS_DUPLICATE_KEY <name>`, `SECRETS_MISSING_KEY <name>`, `SECRETS_EMPTY_VALUE <name>` |
| `command_queue`, `result_queue` | the key may read the queue attributes | an exception class name, e.g. `ClientError` (wrong URL, key or policy - the AWS error code is not shown, G-9), `EndpointConnectionError` (network/proxy) |
| `pm_read_only` | the PM login has no INSERT/UPDATE/DELETE on the 12 tables | `PM_WRITE_PERMISSION` (ask the DBA to remove the grant), `PM_PERMISSION_UNVERIFIED`, `PM_PERMISSION_CHECK_FAILED` (connection/login) |
| `ehr_read` | the EHR answers `SYSTIMESTAMP` | `EHR_SERVER_TIME_FAILED` (login, TNS, thick-mode client), `EHR_SERVER_TIME_INVALID` |
| `work_dir` | the work folder is writable | an OS error class name |

   After a `config`/`secrets` FAIL the other lines read `FAIL <name> SKIPPED`; if the runtime cannot be built (e.g. a
   package missing, `PM_TLS_UNAVAILABLE`) every check line carries that code. Exit code 0 = all PASS, 1 = a check
   failed, 2 = config/secrets error. Every line must say PASS before step 7.
7. Double-click **`3_install_task.cmd`**: registers the per-user scheduled task **"Oregon Sync Agent"** (logon trigger,
   `pythonw -m oregon_sync.agent.launcher` - the launcher starts `-m oregon_sync.agent.main run` from the current version,
   see 11.9 - working folder = the bundle) via `schtasks /Create /XML`; if Task Scheduler
   refuses, adds the HKCU Run value `OregonSyncAgent`. It prints which one it used. **Neither has been tried on the client
   machine.** Start now: `schtasks /Run /TN "Oregon Sync Agent"` (task) or sign out and in (Run entry).
8. Confirm it runs: `%LOCALAPPDATA%\oregon_sync\agent.log` has `agent_started client=oregano`.

**Stop / uninstall.** `4_stop.cmd` creates `%LOCALAPPDATA%\oregon_sync\STOP`; the agent finishes the current command and
exits (`agent_stopped reason=STOP`). Delete the STOP file before the next start (the agent refuses to start while it
exists). `5_uninstall.cmd` removes the task and the Run entry; the bundle folder and `%LOCALAPPDATA%\oregon_sync` stay.

**Where things are.** `%LOCALAPPDATA%\oregon_sync\`: `agent.log` (5 MB x 3 rotations, counts and codes only),
`journal.jsonl` (finished commands, so a redelivered message is answered without re-running), `agent.lock` (one agent per
Windows user: a second start exits with "another agent is already running"), `STOP`, `work\` (temp files, removed after
every command), `.env.config`.

**RDP.** Disconnecting the RDP session keeps the agent running; **signing out stops it** (commands then wait in the queue;
after 7,200 s without a result the controller marks the run `agent_unavailable`). There is no startup retry if VPN/AWS
is down at logon (ledger minor): if `agent.log` shows `agent_stopped code=...` right after logon, start it again.

---

## 6. Synthetic dry run on the real infrastructure

Goal: prove the AWS side, the controller image, the box load, the link SQL and the ETL with synthetic data before any real
data flows. Tool: `oregon_sync/tools/make_synthetic_source.py` (12 synthetic patients, an EHR schema, a document drop
with 3 rejects; it writes only into a SQL Server database named `oregon_sync_test*` and the `ML` schema of an Oracle XE).

**Constraints found in the code (plan around them):**
- The controller always stages into `oregano_stage` (`Box` default; no setting) and reads the ETL export of client
  `oregano`; a second client code would not work (the box role reads `oregano/*` only, `run_etl.py` accepts only
  `oregano`). The dry run therefore uses the **production stack and staging database, before go-live**, and both are
  cleaned afterwards (G-6).
- Approving the dry-run migration load writes the `migration_done` mark, after which a real migration is refused
  (`MIGRATION_DONE`) without a state reset. **Recommendation: dry-run Phase 1 only and reject its load**; prove Phase 2
  with the targeted checks of section 9 and the first production delta (every delta waits for approval; a rejected delta
  leaves the marks, so the next cycle finds the same changes). A full Phase 2 dry run needs a state reset afterwards
  (`teardown-sync`, an admin deletes the retained table, `deploy-sync`, re-attach the agent policy, push the image again).
- The synthetic sources must be reachable by the agent. Recommended: run the agent from a **workstation of ours** (not
  the client machine) with SQL Server 2022 and Oracle 11g XE containers, using the agent bundle and the agent IAM key;
  the client-machine agent must not run at the same time (both would take commands from the same queue). Rotate the key
  afterwards (11.4).

**Steps** (workstation; Docker; the bundle unpacked; Python with the bundle's requirements):
1. Containers: SQL Server 2022 (`docker run -d -p 14330:1433 -e ACCEPT_EULA=Y -e MSSQL_SA_PASSWORD=<pw>
   mcr.microsoft.com/mssql/server:2022-latest`, as in `test_pm_source_docker.py`) and an Oracle 11g XE image (**not
   confirmed**: no image is named in the repo) with a user `ML`.
2. Load the synthetic source (passwords from the environment only):
   ```powershell
   $env:OREGON_SYNC_TEST_MSSQL_PASSWORD = '<pw>'; $env:OREGON_SYNC_TEST_ORACLE_PASSWORD = '<ml pw>'
   py -m oregon_sync.tools.make_synthetic_source pm --server localhost --port 14330 --user sa --database oregon_sync_test_dryrun
   py -m oregon_sync.tools.make_synthetic_source ehr --dsn localhost:1521/XE
   py -m oregon_sync.tools.make_synthetic_source attachments --out C:\oregon_synthetic_drop
   ```
   (create the database `oregon_sync_test_dryrun` first; the generator refuses any other name.) In the XE, create a
   read-only user `ONASMARTLINKS` with SELECT on every `ML` table (the runner's fixed login - standard Oracle SQL as
   SYSTEM, not part of the app), add the XE to a `tnsnames.ora` (`TNS_ADMIN`) under an alias, and put an Oracle Instant
   Client on `PATH` (thick mode for 11g).
3. `agent_config.dryrun.json`: as section 5 with `pm_server` `localhost`, `pm_port` 14330, `pm_database`
   `oregon_sync_test_dryrun`, `pm_user` `sa`, `pm_allow_unencrypted` `true`, `ehr_tns_alias` = the XE alias,
   `attachments_root` `C:\oregon_synthetic_drop`, `manifest_file` `C:\oregon_synthetic_drop\metadata.csv`, `window`
   `06:00-05:59` (almost all day). Then
   `py -m oregon_sync.agent.main check --config agent_config.dryrun.json` (all PASS except `pm_read_only`, which fails with
   `PM_WRITE_PERMISSION` for `sa` - expected here) and `py -m oregon_sync.agent.main run --config agent_config.dryrun.json`.
4. Box: `00_stage_init.sql` once (section 7.2). Manifest hash (lower case):
   `(Get-FileHash -Algorithm SHA256 C:\oregon_synthetic_drop\metadata.csv).Hash.ToLower()`.
5. `controller start-run --phase migration --manifest-sha256 <hash>`; follow `controller status` to `status=building
   ... waiting_for=etl-done`.
6. **Verify before any real data flows** (box, `.\deploy.ps1 -Action shell -Client oregano`; counts only):
   - `SELECT table_name, rows_landed, rows_loaded, conversion_nulls FROM stage.batch_log` in `oregano_stage`: landed =
     loaded for every table; `conversion_nulls` 0 for PM tables.
   - Character fidelity: the synthetic first name `Zoë` arrives as `Zoë` (not `Zo?`), the CRLF appointment note keeps
     its line break, `Middle` is `''` for one patient and NULL for another, the address starting with a backslash keeps
     exactly one backslash (synthetic data: these values may be looked at).
   - The controller log has `stage_load ... nuls_dropped=0` per batch.
   - `20_appt_clinical_link.sql` runs and prints one count row per segment.
   - `python etl\run_etl.py oregano --src-db oregano_stage` completes (note run N); `controller etl-done --etl-run N`;
     `controller status` reaches `awaiting_approval load_id=L00x`.
   - `reconciliation.json`: `balanced: true`; `documents.not_uploaded` = 1 each of `rejected/DUPLICATE_DOCUMENT_ID`,
     `rejected/FILE_MISSING`, `rejected/ID_SCIENTIFIC_NOTATION`; `population.excluded_by` = `no_patient_id 1`,
     `not_included 1`. (The ETL's own rules may exclude more synthetic rows than the test stand-in - read the counts.)
7. `controller reject-load L00x --by "<name>" --reason DRY_RUN` (run -> failed; a new migration may start).
8. Clean up (G-6): stop the workstation agent (`STOP` file), drop and re-create `oregano_stage` on the box (drop the
   database with sqlcmd as sa, then `00_stage_init.sql`), have an admin delete the dry-run prefixes
   `oregano/sync/<dry-run run id>/`, `oregano/sync/documents/` (synthetic documents only at this point) and
   `oregano/athena-loads/L00x/` (the deployer has no `s3:DeleteObject`), rotate the agent key. The load counter is not
   reset: the production migration load will be the next number (e.g. `L002`), not `L001`.

The same scenario runs automatically in `oregon_sync/tests/test_e2e.py` once Docker is available (section 9, check D-1).
While the dry run is on, `controller pause-schedule --by "<name>"` is harmless (no migration is approved, so no delta can
start anyway).

---

## 7. Phase 1 production run

### 7.1 Before the night
- Section 9 groups A-C ticked; **D-1 decided (and the ETL changed if "populate") - it cannot be fixed after L001**.
- Agent installed and `2_check.cmd` all PASS; `controller status` prints `run=none`, the marks line and `schedule=active`.
- Confirm the box carries the tag `Workload=data-migration`, or every staging load is AccessDenied (check A-2).
- A rehearsal with real data shares the staging database, state table and prefixes with production; plan it as the real
  L001 or reject it.
- The document drop and `metadata.csv` final (any later change fails the attachments steps with `MANIFEST_CHANGED`).
  Hash: `(Get-FileHash -Algorithm SHA256 <drop>\metadata.csv).Hash.ToLower()` on the client machine (the controller wants
  64 lower-case hex characters, else `BAD_MANIFEST_SHA256`).

### 7.2 Box: the staging database (once per box, before the run reaches `loading`)
As `etl/RUNBOOK.md` "Sync staging run": copy `etl/sql/stage/00_stage_init.sql` (and `20_appt_clinical_link.sql`) to
`s3://<bucket>/oregano/inbound/sql/`, then in a box shell (`.\deploy.ps1 -Action shell -Client oregano`), with the sa
password fetched on the box exactly as the script header shows:
```
sqlcmd -S localhost -U sa -C -b -d master -v STAGE_DB="oregano_stage" -i /tmp/sql/00_stage_init.sql
```

### 7.3 Start (at the start of the night window)
```
controller start-run --phase migration --manifest-sha256 <hash>      # prints: started run=R<yyyymmddhhmmss> phase=migration
```
Start it at the beginning of the window: the bootstrap commands (`ping`, `list_patients`, `snapshot_pm` - a full
fingerprint read of about 3.2 million PM rows -, `snapshot_ehr_mark`) are **not** limited to the window; only the
`extract_*` commands are. Refusals: `MIGRATION_DONE` (a migration was already approved), `MIGRATION_AWAITING_APPROVAL`,
`RUN_ACTIVE`, `BAD_MANIFEST_SHA256` (exit 2).

### 7.4 What `status` shows, stage by stage
| Run status | Lines to read |
|---|---|
| `planning` | `outstanding_bootstrap=list_patients,snapshot_pm,...`, `bootstrap_done=...`; `last_result_at` moves as answers come |
| `extracting` | `batches=N`; `step=pm planned=.. sent=.. verified=..` (also `ehr`, `attachments`); `outstanding_steps=B0001/pm,...`; at most 3 batches in flight |
| `loading` | `batches_loaded=n/N` (one batch per controller tick) |
| `building` | `batches_loaded=N/N waiting_for=etl-done`, later `etl_run=N`, then `load_id=L00x`; `build_refused=<CODE>` if a build was refused |
| `awaiting_approval` | `load_id=L00x` |
| `delivered` | after `approve-load` |
Every output also carries `mark_pm=.. mark_ehr=.. mark_migration_done=.. mark_last_load=.. pending_marks=..` and
`schedule=paused|active`; `failed_in=...` for a failed run; the pending-appointments warning when the run's load carries
its appointment baseline.

**Expected durations: UNKNOWN** (nothing was ever run against the real databases). Sizes from M0: about **98,160
patients -> 197 batches of 500**; about **3.2 million PM rows** per snapshot (PatientVisitDiags 985k the largest), 486,689
PM appointments. The agent runs one command at a time; extracts run only inside the window and are refused outside it
(`OUTSIDE_WINDOW`, retried after 15 minutes without losing an attempt), so Phase 1 may span several nights. Record the
first night's timings (start/end per command kind from `agent.log`) - they are the first real numbers.

### 7.5 Abnormal states and what to do
| You see | Meaning | Do |
|---|---|---|
| `status=agent_unavailable` | no result for 7,200 s while commands were outstanding (agent signed out, stopped, VPN down - or one extract running longer than 2 h, G-7). The controller exited 3 once; ECS restarted it; it now idles | fix the agent (`agent.log`, STOP file, RDP sign-out). It resumes by itself when the agent answers an outstanding command; or `controller resume`. If `status` shows `agent_unavailable` with nothing outstanding, run `resume`. Exit code 3 during a long batch clears itself when the result arrives |
| controller log `stage_load_retry ... code=<CODE> attempt=n` | a batch load failed; up to 4 attempts per batch, waiting 5 / 15 / 45 minutes after the 1st / 2nd / 3rd failure | fix the cause if it repeats (box stopped, `00_stage_init` not run, `PYTHON_TOO_OLD`, ...) |
| `status=failed failed_in=loading` | the 4th consecutive failed load of one batch; log `stage_load_failed ... code=` | fix the cause, then `controller resume` (back to `loading` with the attempts reset; nothing is extracted again). Refused `NOT_ACTIVE` if that run is no longer the active run (a newer run was started) |
| `build_refused=<CODE>` | the load build was refused (e.g. `EXPORT_FILE_MISSING`, `KEY_COLUMN_MISSING`, `CSV_PARSE`); log `load_refused ... code= file=` | fix the cause, then `controller etl-done --etl-run N` again (same or newer N) |
| `status=failed failed_in=extracting` | an extract step failed for good (`BAD_PARAMS`, `MANIFEST_CHANGED`, or 3 attempts); log `run_failed run=... steps=B0001/pm`. A batch failing with `PM_EXTRACT_FAILED` names the table; find the offending row at the source | fix, then `controller resume`: a run that failed in `extracting` can be resumed - its failed steps go back to planned and are sent with new ids, verified batches are kept. Refused `NOT_ACTIVE` if that run is no longer the active run |
| `status=failed` (no `failed_in`) | a bootstrap kind failed 3 times; log `bootstrap_failed` | fix, then a new `controller start-run --phase migration ...` (allowed: nothing was approved) |
| `invalid_pm_ids=N` | N listed PM PatientIds do not match `[A-Za-z0-9-]{1,20}` after trimming; their EHR data and documents are not extracted (the rest of the batch is) | fix the ids at the source |
| `command_failed code=StaleState` (sub-command output / log) | the state changed meanwhile | check `status` and repeat the command |
| a command that never finishes (same `outstanding_steps` for hours, agent busy or crashing on it) | poison command | `controller fail-run --reason POISON_EHR_BATCH` (any identifier-shaped code), fix, start a new run |

### 7.6 The ETL step and the load
Follow `etl/RUNBOOK.md` **"Sync staging run (Phase 1)"**: `20_appt_clinical_link.sql` on the box, then
```
python etl\run_etl.py oregano --src-db oregano_stage          # note the run number N it prints
controller etl-done --etl-run N                                # refused ETL_EXPORT_MISSING if run_N was not exported
controller status                                              # status=awaiting_approval ... load_id=L00x
```
`etl-done` also refuses `ETL_EXPORT_STALE` when `run_N`'s export was written before the run's last batch was staged (run the
ETL again) and, for a delta, `ETL_RUN_NOT_NEWER` when N is not newer than the ETL run of the baseline load's run.
- Use the same `--from-date` (the default) for every ETL run that feeds the sync; a different value on a later cycle
  removes old appointments from both files and, once appointments are diffable, produces false `deleted in source`
  cancellations.
- The ETL issue count "not a patient appointment" is always 0 on a sync run (only ApptKind 1 is extracted).
- Check the link SQL counts on the first run (time zones of EHR dates vs PM appointment times; PM facility names vs EHR
  locations).

### 7.7 Review `reconciliation.json`
`s3://<bucket>/oregano/athena-loads/L00x/reconciliation.json` (counts only; the files next to it are PHI):
- `files.<name>.csv`: `rows` (data rows), `manifest_rows` (= rows when hashed), `distinct_keys`, `duplicate_keys`,
  `key`; `note` on the appointment files when the composite key was used (D-1); `hashed: false` for `provider_worksheet`.
- `clinical.<EHR output>`: `rows_in` (rows of every batch file) = `rows_out` (rows written) + `excluded_rows`,
  `batches`. Clinical rows and documents of a patient who is not in the exported demographicsmatch (excluded by the ETL)
  are counted, never delivered; totals in `excluded` (`excluded_patients`, `excluded_clinical_rows`,
  `excluded_document_rows`). The manifests of S01-S04 carry `#volatile=["Extraction Date"]` (section 8).
- `documents`: `rows_in` = `uploaded` + sum of `not_uploaded` (`status/REASON` counts) + `excluded_rows`,
  `uploaded` = `rows_out`.
- `staging.<table>`: `landed` / `loaded` / `nulled` summed over the batches.
- `population`: per patient file `in_run` / `not_in_run` (must be 0; clientrecordnumber also `other_category`, e.g. the
  Legacy EHR ID rows); `patients` = `exported` + `excluded`; `excluded_by` = `no_patient_id`, `not_included` (obsolete),
  `dropped_by_etl`; `unlisted`.
- `balanced: true` only when all of the above hold and `exported > 0`. **`balanced: false`** = something does not add up
  (rows lost, wrong or old ETL run - e.g. the ETL read the restored copy instead of `oregano_stage`): find out why before
  anything else. `approve-load` refuses it (`LOAD_UNBALANCED`) unless `--allow-unbalanced` is given after review.
- First real load: compare one non-ASCII value between PM and staging.

### 7.8 Approve or reject
```
controller approve-load L00x --by "<name>"              # copies the load's athena files to L00x/approved/; prints files=<n>
controller reject-load L00x --by "<name>" --reason WRONG_ETL_RUN   # run failed; a new migration run may start
```
`approve-load` works in this order: (1) server-side copies of exactly the files recorded on the load (never `_hashes/`,
`_state/` or the report) into `approved/`; (2) the load `approved`; (3) the marks (pm, ehr, `last_load`, and
`migration_done` for the migration); (4) the run `delivered` - last, so a finished run always has its marks. Every step is
idempotent:

| State a crash left | `approve-load` | `reject-load` | `fail-run` | a delta start |
|---|---|---|---|---|
| load awaiting, copies partly done | repeats everything | allowed | allowed | `RUN_ACTIVE` |
| load approved, marks partly written, run awaiting | finishes (marks, then delivered) | `APPROVAL_IN_PROGRESS` | `APPROVAL_IN_PROGRESS` | `RUN_ACTIVE` / `APPROVAL_IN_PROGRESS` |
| run delivered | no change (re-writes any missing mark) | `APPROVAL_IN_PROGRESS` | `RUN_FINISHED` | allowed |

**`APPROVAL_IN_PROGRESS` means approve-load started; the only way forward is to repeat the same `approve-load`.**
Refusals before anything is copied: `LOAD_UNBALANCED` (review, then `--allow-unbalanced`), `LOAD_FILE_MISSING <file>` (a
file recorded on the load is not in S3: nothing copied - find out why, rebuild with `etl-done` if needed),
`RUN_NOT_AWAITING_APPROVAL` / `RUN_FAILED` (the load's run is not waiting for approval), `EMPTY_LOAD` (no files and no
`--allow-unbalanced`), `NOT_AWAITING_APPROVAL`. `reject-load` marks the load `rejected` and its run `failed`
(`failed_in=approval`); marks never move. Deliver only the files of an **approved** load (a crash during copies followed
by `reject-load` can leave copies under a rejected load's `approved/` - ledger minor).

After the migration approval a new migration is refused (`MIGRATION_DONE`) and **the first delta starts on the next
controller tick** (no delta run yet, G-8): import L001 into athena before you approve L002. `pause-schedule` before
approving L001 if the first delta must not start at once.
An L001 approved by a controller older than M6 must be approved once more to write `last_load` (nothing copied again).

**Delivery to athena is manual and out of scope of the app:** download `oregano/athena-loads/L00x/approved/` (PHI) and
deliver it the agreed way. Import only from `approved/` of a load whose `approve-load` printed `approved` and whose run is
`delivered`. Do not import `provider_worksheet.csv`, `clinical/EHR_S00_patient_scope.csv` or the `*_B` lookup files into
athena. `approved/` also contains `provider_worksheet.csv`, `clinical/EHR_S00_patient_scope.csv` and the
two lookup outputs, which are not athena import files (G-10). `documents.csv` lists only uploaded documents; their files
stay under `oregano/sync/documents/<sha[:2]>/<sha><ext>` (its `s3_key` column) and must be delivered separately.

---

## 8. Phase 2 - delta cycles

**How the scheduler works.** The service loop starts a delta run by itself when the migration was approved, no run is in
progress (`planning`, `extracting`, `agent_unavailable`, `loading`, `building`, `awaiting_approval` all block), and either
`SYNC_INTERVAL_HOURS` (default 24) passed since the latest delta run started (no delta yet: due at once) - **unless the
schedule is paused** - or `controller sync-now` was asked (honoured even while paused; the request is cleared only once its
delta started; refused `NO_MIGRATION` before the migration was approved). `start-run --phase delta` does the same by hand.
Deltas run at any time (`phase: delta` bypasses the window) and have no attachments step unless started by hand with
`--manifest-sha256`: documents added after go-live are not delivered by scheduled deltas.

**Schedule control.**
```
controller pause-schedule --by "<name>"      # prints schedule=paused: no interval-triggered delta from now on
controller resume-schedule --by "<name>"     # prints schedule=active
```
`status` shows `schedule=paused|active` (the operator's name is stored, not logged). A run already in progress is not
stopped by a pause; an explicit `sync-now` still runs while paused.

**Per cycle:** follow `etl/RUNBOOK.md` **"Delta cycle (Phase 2)"**: `controller status` (`phase=delta status=building
waiting_for=etl-done`, `touched patients=.. from_pm=.. from_ehr=.. both=.. new=.. unknown_ehr_ids=.. invalid_ehr_ids=..
excluded_ehr_ids=..`), the ETL on the full staging database, `controller etl-done --etl-run N`, review, approve or reject.
`unknown_ehr_ids` > 0 = EHR-changed ids that are not in the current PM patient list (worth a look, counts only);
`excluded_ehr_ids` = EHR changes of patients flagged not included (not touched; a PM-side change still re-extracts them).
PM PatientIds are trimmed before they are matched with the EHR ids (a padded PM id still matches). `etl-done` for a delta
refuses `ETL_RUN_NOT_NEWER` unless N is newer than the ETL run of the baseline load's run.

**Planning faults and re-baseline.** `failed_in=planning` (controller log `delta_planning_failed code=PM_BASELINE_MISSING
| PM_SNAPSHOT_MISSING | PATIENT_LIST_MISSING | CHANGED_IDS_MISSING | <snapshot code> | <AWS code>`) means the previous
snapshot, a patient list or the changed-ids file could not be used. A transient error only defers planning
(`delta_planning_deferred`; the result message is kept and redelivered). Re-baseline with
`controller sync-now --full-snapshot`: that delta ignores the previous snapshot and re-extracts **every listed patient**
(about the Phase 1 volume - long; the load still sends only real changes); `status` shows `full_snapshot=true`. A pending
full request survives a later plain `sync-now` (full wins). A delta start without an EHR watermark mark is refused
`NO_MIGRATION`. After changing an ETL rule or crosswalk that changes which patients are included, run `sync-now
--full-snapshot`. First `snapshot_pm` on the real database: a non-numeric or negative primary key fails delta planning with
`BAD_SNAPSHOT_ROW`. Run EXPLAIN PLAN for `changed_patients.sql` and compare the EHR server time with a `DB_UPDATED_DATE`
before enabling deltas (checks D-2, D-3).

**Outcomes.**
- **`outcome=empty`**: nothing to send - no file to deliver, no file refused, and the staging counts balance (a cycle with
  unbalanced staging counts is never `empty`: it waits for approval, unbalanced). A delta that touched no patient ends
  `empty` straight after its bootstrap (no loading, no ETL). Nothing to approve; its pending marks advance at once: `pm`
  (this run's snapshot), `ehr` (the new watermark) and, when a load was built, `last_load` = that empty load (it carries
  the full-state manifests, so the next delta diffs against it).
- **`awaiting_approval`**: review `reconciliation.json` - per file `added`, `changed`, `removed`, `unchanged`, `to_send`,
  `sent`, `key`; `appointments` (`added`, `changed`, `deleted`, `to_send_<file>`, `sent_<file>`, `to_cancel`,
  `cancellations`) or a `note`; `clinical` (+ `excluded_rows`); `excluded`; `notes`; `appointments_pending`; `balanced`.
- **Appointments not comparable** (D-1): carried, pending, warning line, **approvable without any override**; an
  appointment-only change under the unsafe key ends `empty`; a repeated appointment id keeps them pending too (in the
  baseline: carried into every later load until the appointments are re-migrated).
- **`key changed since baseline`** (any other file): the file is not compared, its baseline is carried forward unchanged,
  the load is **not balanced** - approve after review with `--allow-unbalanced` (a load with no file to send approves only
  that way: no copies, the marks move). A PM file (full export every cycle) sends its pending changes once the key is
  settled; for **clinical files and documents** (only touched patients' rows each cycle) the affected changes go out only
  when the patient is touched again, or with `sync-now --full-snapshot` once the key is settled.
- **Rejected delta** (`reject-load`): marks stay; the next cycle diffs against the same baseline and finds the same
  changes again (plus new ones).
- `clientrecordnumber.csv` in a delta holds **NEW keys only (number + category)** and must be imported in **INSERT
  mode, never in update/replace mode** (an update-mode import of this partial file would blank every other patient's
  numbers); a returning patient or a newly linked EHR MRN yields an insert row for an existing patient. **Confirm the import
  mode with athena before the first delta import; until it is confirmed, the delta CRN file is not imported** (D-9).
- `appointment_cancel.csv`: appointments deleted in PM, `Appointment Cancel Reason` = `deleted in source`.
- Patients or encounters gone from the export are counted `removed` and not sent; deleted clinical entries are not
  detected (D-6).

**Excluded patients.** In the full load and in every delta, clinical rows and documents of a patient absent from the
`demographicsmatch` export (excluded by the ETL - obsolete, no PatientId, a rule) are not sent, only counted
(`excluded_rows`, `excluded`). Rows already delivered for a patient the ETL excludes later stay in athena.

**Changes between cycles.** A future-dated stop date passing in the EHR (problem/medication/allergy status derived from the
current date) is delivered only when the patient is next touched; a policy that terminates between cycles leaves the export
and is only counted `removed`. Never delete (or lifecycle-expire) anything under `athena-loads/` or `sync/<run>/snapshots/`:
deltas need them (check D-12).

**Days and volatile columns.** `Extraction Date` (S01-S04, `TO_CHAR(SYSDATE)`) is a run stamp: it stays in the files but is
left out of the row hash (`#volatile=` in the manifest), so a clinical row re-extracted on a later day is not re-sent; a
file without the column is refused `VOLATILE_COLUMN_MISSING`, and manifests with different volatile lists are treated as
`key changed`. No PM output column is a run stamp, but two PM rules depend on the date of the ETL run: the
future/history appointment split (`appt_start >= $(TODAY)`) - a row moving from the future to the history file as days
pass is unchanged for the joint appointment diff - and which insurance policies are exported (a policy terminated before
`GETDATE()` drops out: counted `removed`, not sent as a change). Run each cycle's ETL right after its staging so the
export reflects that cycle's day.

---

## 9. First-run verification checklist

Tick each on the first real use. "Fails" column = what to do. Paste back counts/codes only.

**A. AWS and IAM**
| # | Check | How | If it fails |
|---|---|---|---|
| A-1 | Template valid, stack deploys | `validate-template`, `deploy-sync`, `sync-status` (section 3) | stack events -> fix template/policy; paste back event reasons |
| A-2 | Box instance tag `Workload=data-migration` | EC2 console / `aws ec2 describe-instances` on the box id | the controller cannot start/stop/describe it: tag the box (admin) |
| A-3 | No existing role name contains `-sync-` besides the stack's | IAM console role search | rename or exempt (admin), else the Deny guard blocks it |
| A-4 | Box role can read `oregano/sync/*` | first batch load: no `S3_COPY_FAILED` | widen the box role read scope (box stack) |
| A-5 | Controller task role: DynamoDB `GetItem` / `PutItem` / `UpdateItem` / `Query` only, `ssm:DescribeInstanceInformation`, S3 on `oregano/extracts/*` (incl. HeadObject) | first `start-run` / first load / first `etl-done` without `AccessDenied` in the log | fix the role (boundary first) |
| A-6 | Box sa secret readable on the box (KMS key) | first load: no `SQL_FAILED MSG=18456` | grant the box role decrypt (admin) |
| A-7 | Agent key + policy | `2_check.cmd` `command_queue` / `result_queue` PASS | wrong URL/key/policy |
| A-8 | Real SQS/S3/DynamoDB/SSM behaviour | first run end to end | logs (codes) |

**B. Controller image and ECS**
| # | Check | How | If it fails |
|---|---|---|---|
| B-1 | Image builds (CRLF checkout: there is no `.gitattributes eol=lf`) | `docker build` (section 4) | convert the Dockerfile to LF and rebuild |
| B-2 | `/tmp` writable for uid 10001 under the read-only root | first load build writes temp files: no `PermissionError` / `OSError` in the log | fix the volume / Dockerfile |
| B-3 | One controller only | `sync-status`: `running=1` during deployments too | check the deployment settings |
| B-4 | Fargate ephemeral storage vs the largest export | the largest file (`PatientVisitDiags`-sized exports, clinical concatenations) streams through `/tmp`; default Fargate storage 20 GiB (task definition sets none) | add `EphemeralStorage` to the task definition (template change) |
| B-5 | One-off sub-commands and their output (never executed) | `.\deploy.ps1 -Action sync-run -Client oregano -Command "status"`, then `aws logs tail ... --log-stream-names controller/controller/<task id>` | check the deployer statements (2.2 step 7); the network-configuration JSON and stream name follow the AWS CLI docs only (G-3) |
| B-7 | ECR push with the deployer profile | section 4 | `SyncEcrLogin` / `SyncEcrPushImage` applied? |
| B-6 | No deploy while `loading` or `building` | look at `status` before every deploy | wait, or accept a restarted step |

**C. Agent on the client machine**
| # | Check | How | If it fails |
|---|---|---|---|
| C-1 | `pip install` on Python 3.15 | `setup.cmd` prints `OK - packages installed` | paste back the pip messages |
| C-2 | Scheduled task (per-user XML) or Run-key fallback | `3_install_task.cmd` message; after logon `agent_started` in `agent.log` | try the fallback; on-site adjustment |
| C-3 | Thick-mode Oracle client and TNS found | `2_check.cmd` `ehr_read` PASS | set `TNS_ADMIN`, check the Oracle client folder |
| C-4 | PM read-only login | `pm_read_only` PASS | DBA removes write grants |
| C-5 | python-tds exception types for transient PM faults | watch `agent.log` during the first night: a PM network blip should end as `transient code=...` (retried), not `status=failed code=QUERY_FAILED` | ledger minor (Task 2.4): the pytds exception map is unknown; report the class names seen |
| C-6 | The 7,200 s silence rule vs the longest extract | longest single command in `agent.log` (EHR batch of 500, `snapshot_pm`) | if > 2 h, expect `agent_unavailable` flips that resume by themselves (G-7) |
| C-7 | RDP disconnect keeps the agent alive | disconnect, wait, check `agent.log` keeps polling | keep the session signed in |
| C-8 | Free disk for the work folder | check free space on the client machine by hand (the `ping` result carries `free_gb`, but nothing logs or shows it - not confirmed where to read it); work files are removed after each command | move `work_dir` |

**D. Data, SQL and loads**
| # | Check | How | If it fails |
|---|---|---|---|
| D-1 | Docker tests, once Docker is available | containers as in section 6; set `OREGON_SYNC_TEST_MSSQL_HOST`, `_PORT`, `_USER`, `_PASSWORD` (and `OREGON_SYNC_TEST_ORACLE_DSN`, `_PASSWORD`, optional `_LIB_DIR` for the e2e test); `py -B -m pytest oregon_sync etl/tests -q -m docker -p no:cacheprovider` | fix and re-run; includes the money format expectation `TotalFee` = `120.5000` (depends on pytds' scale - ledger minor) and `etl/tests/test_appt_link.py` (the link SQL) |
| D-2 | `changed_patients.sql` parses on 11g and is cheap | in SQL Developer on the client machine: `EXPLAIN PLAN FOR` the statement (with a `:since` value), read the plan for full scans of the ten tables; run once with a recent `:since` and time it | if slow: ask the DBA about indexes on `DB_UPDATED_DATE`/`DB_CREATE_DATE`, or narrow; before enabling Phase 2 |
| D-3 | EHR DB server clock / time zone vs the watermark | after the migration approval `status` shows `mark_ehr=<server time at the bootstrap>`; compare it with the run's `started_at` (UTC) and the local time then; ask the DBA whether `DB_UPDATED_DATE` is written in the same clock/zone as `SYSTIMESTAMP`. `since` = watermark - 1 h | if the clocks or zones disagree, widen the overlap (code change) |
| D-4 | PM SQL against the real server (SQL Server version, PK casing, `ApptKind = 1`) | first `list_patients`, `snapshot_pm`, `extract_pm` results ok; `_columns` reference file complete (else `PM_COLUMNS_INCOMPLETE`) | log codes (`PM_*`); version unknown (T-SQL needs 2008+) |
| D-5 | BULK INSERT / code page / UTF-8 | first batch: `stage.batch_log` landed = loaded; a non-ASCII name intact (dry run, section 6) | `LOAD_FILE_ROWS`, `LOAD_FILE_SHAPE`, `SQL_FAILED MSG=n`: report the code; `CODEPAGE='RAW'` + `Latin1_General_100_CI_AS_SC_UTF8` landing columns are the ruling to verify |
| D-6 | Character fidelity (code-page `?` substitution, silent truncation to `(n)`) | not counted by the loader (ledger minor): spot-check synthetic values in the dry run | report; loader change |
| D-7 | `mssql` account reads the batch files, python3 >= 3.10 on the box | first load: no `PYTHON_TOO_OLD`, no access error | install python3.10+, fix permissions |
| D-8 | NUL characters | log `stage_load ... nuls_dropped=<n>` | n > 0 is allowed (they are removed); report the count |
| D-9 | Link SQL counts plausible | `20_appt_clinical_link.sql` count rows per segment; M0 expected about 83% of office-visit notes linked | report counts; D-4 decision |
| D-10 | ETL against the staging database | `run_etl.py ... --src-db oregano_stage` completes; its own recon (`etl.recon`) balances | `etl/RUNBOOK.md` "When a run fails"; the ETL issue count "not a patient appointment" reads 0 by design (non-patient appointments are not extracted) |
| D-11 | Time zone of EHR dates vs PM `ApptStart`; PM facility names vs EHR location names | link counts (`same_day_location` may never fire) | accept or adjust the link SQL |
| D-12 | Retention of `oregano/athena-loads/` and `oregano/sync/` | the bucket lifecycle expires only objects tagged `retention=transient`; the app writes untagged objects -> kept. Deltas need the previous load's `_hashes/` and `_state/` | never delete a load folder while deltas run; delete only after cutover sign-off |
| D-13 | Extracts made before commit `13fbdc1` (NULL as empty) | there should be none in production | re-extract, never load them |
| D-14 | `Extraction Date` left out of change detection (S01-S04) | first delta on a later day: `reconciliation.json` `clinical.EHR_S0x.unchanged` counts the re-extracted rows of touched patients, `changed` only real edits; no `VOLATILE_COLUMN_MISSING` refusal | report the counts; a refusal means a query's header changed |
| D-15 | Appointment key in L001 (D-1) | L001's `reconciliation.json`: appointment files' `key` = `["Appointment Record Number 1"]` and `duplicate_keys` 0 (if D-1 = populate) | stop before approving L001: the key cannot be changed later |
| D-16 | Pending appointments in deltas | `status` / `approve-load` warning lines; `appointments_pending` | expected while D-1 is not done; a repeated id needs a source fix |

---

## 10. Cutover freeze

1. Announce the freeze; the client stops entering data in the old systems.
2. **Pause the schedule** so no interval cycle starts on its own: `controller pause-schedule --by "<name>"` (prints
   `schedule=paused`; `status` shows it). A run already in progress continues.
3. Let any run in progress finish (approve or reject its load). Then the final cycle on demand - `sync-now` is honoured
   while paused: `controller sync-now`; ETL, `etl-done`, review, `approve-load` (or confirm `outcome=empty`).
4. Check `status`: the last run `delivered` or `outcome=empty`, `schedule=paused`, no pending appointment warning you have
   not accepted (D-1).
5. Stop the agent: `4_stop.cmd` on the client machine (it finishes the current command), then `5_uninstall.cmd`.
6. Optional, once nothing more will run: stop the controller service
   (`aws ecs update-service --cluster <cluster-arn> --service slh-migration-oregano-sync-controller --desired-count 0
   --profile slh-migration-deployer --region us-east-1`); one-off sub-commands (`sync-run`) still work.
7. Deliver the last approved files to athena (manual).
To undo the freeze before cutover: `controller resume-schedule --by "<name>"` and start the agent again.

---

## 11. Operations reference

### 11.1 Controller sub-commands (`python -m oregon_sync.controller.main <sub-command>`, run as `controller <sub-command>`)
Exit codes for all: **0** done, **1** unexpected error (logged by class name), **2** refused request or configuration error
(`<sub-command> refused: <CODE> [<detail>]` on stderr), **3** (`run` only) agent judged silent.

| Sub-command | Purpose |
|---|---|
| `run` | the service loop (image default): results in, commands out, stages, scheduler, until SIGTERM |
| `start-run --phase migration\|delta [--manifest-sha256 X]` | create a run and send the bootstrap commands; `X` adds the attachments step |
| `status [--run R]` | counts and ids of the active (or given) run, marks, outstanding commands |
| `etl-done --etl-run N [--run R]` | the ETL run N is exported (`oregano/extracts/run_N/demographicsmatch.csv` must exist, written after the run's last staged batch; a delta's N newer than its baseline's): build the load |
| `sync-now [--full-snapshot]` | ask the loop for a delta cycle as soon as no run is in progress (also while paused); `--full-snapshot`: ignore the previous PM snapshot, re-extract every listed patient (re-baseline); a pending full request survives a plain `sync-now` |
| `pause-schedule --by "<name>"` | no interval-triggered delta from now on; prints `schedule=paused` |
| `resume-schedule --by "<name>"` | interval deltas again; prints `schedule=active` |
| `approve-load L00x --by "<name>" [--allow-unbalanced]` | copy the load's files to `approved/`, approve, move marks, run delivered |
| `reject-load L00x --by "<name>" --reason CODE` | load rejected, its run failed (`failed_in=approval`) |
| `resume [--run R]` | `agent_unavailable` -> planning / extracting; failed in extracting / loading -> there (`--help`: "failed in extracting / loading -> there") |
| `fail-run [--run R] --reason CODE` | mark a run failed (e.g. a poison command) |
`--by`: 1-64 characters `[A-Za-z0-9 ._@-]`; `--reason`: `[A-Za-z_][A-Za-z0-9_]{0,63}`. Run them with
`.\deploy.ps1 -Action sync-run -Client oregano -Command "<sub-command and arguments>"` (section 4; never executed).

Codes per sub-command (exit 2): `start-run` - `BAD_MANIFEST_SHA256`, `MIGRATION_DONE`, `MIGRATION_AWAITING_APPROVAL`,
`RUN_ACTIVE`, `NO_MIGRATION`, `APPROVAL_IN_PROGRESS`; `etl-done` - `BAD_ETL_RUN`, `NO_RUN`, `NOT_BUILDING`,
`ETL_EXPORT_MISSING`, `ETL_EXPORT_STALE`, `ETL_RUN_NOT_NEWER`; `sync-now` - `NO_MIGRATION`; `pause-schedule` / `resume-schedule` - `BAD_APPROVER`; `approve-load`
- `BAD_LOAD_ID`, `BAD_APPROVER`, `NO_LOAD`, `NOT_AWAITING_APPROVAL`, `LOAD_UNBALANCED`, `RUN_FAILED`,
`RUN_NOT_AWAITING_APPROVAL`, `EMPTY_LOAD`, `LOAD_FILE_MISSING <file>`; `reject-load` - `BAD_REASON`, `BAD_LOAD_ID`,
`BAD_APPROVER`, `NO_LOAD`, `APPROVAL_IN_PROGRESS`, `NOT_AWAITING_APPROVAL`; `resume` - `NO_RUN`, `NOT_RESUMABLE`,
`NOT_ACTIVE`, `NOT_AGENT_UNAVAILABLE`; `fail-run` - `BAD_REASON`, `NO_RUN`, `RUN_FINISHED`, `APPROVAL_IN_PROGRESS`.

Agent (`py -m oregon_sync.agent.main check|run [--config FILE] [--secrets FILE]`): **0** normal stop / all checks pass,
**1** a check failed / STOP present / already running / stopped on an unexpected error, **2** config or secrets error or the
runtime could not be wired. Synthetic generator: 0 ok, 2 `refused: <CODE>` (not a test database).

### 11.2 Run statuses (`items.RUN_STATUSES`)
| Status | Entered by | Left by |
|---|---|---|
| `planning` | `start-run` (operator) or the scheduler (delta); `resume` / a returning result while the bootstrap is incomplete | bootstrap complete -> `extracting` (delta: `extracting` or `empty`); silence -> `agent_unavailable`; a bootstrap kind failed 3 times -> `failed`; a delta planning fault -> `failed` (`failed_in=planning`; a transient one is retried); `fail-run` |
| `extracting` | bootstrap complete; `resume` / a returning result; `resume` of a run failed in extracting | every step verified -> `loading`; a step failed -> `failed` (`failed_in=extracting`); silence -> `agent_unavailable`; `fail-run` |
| `agent_unavailable` | controller: 7,200 s without a result while commands are outstanding (exit 3 once) | a result for an outstanding command or `resume` -> `planning`/`extracting`; `fail-run` |
| `loading` | every step verified; `resume` of a run failed in loading | all batches staged -> `building`; 4th failed load of a batch -> `failed` (`failed_in=loading`); `fail-run` |
| `building` | loading done | load built -> `awaiting_approval`; delta with nothing to send -> `empty`; an already rejected load -> `failed` (`approval`); `fail-run`. A refused build stays here (`build_refused`) |
| `awaiting_approval` | load built | `approve-load` -> `delivered`; `reject-load` -> `failed` (`approval`); `fail-run` -> `failed` (`operator`), refused with `APPROVAL_IN_PROGRESS` once approval began |
| `delivered` | `approve-load` (after the marks) | final |
| `empty` | delta: no touched patient, or an empty delta load | final (marks committed) |
| `failed` | see above | final; `resume` only for `failed_in=extracting` or `failed_in=loading` (active run) |

`failed_in` (shown by `status`): `planning`, `extracting`, `loading`, `approval`, `operator`, or absent (bootstrap).
Load statuses (`items.LOAD_STATUSES`): `awaiting_approval` (built), `approved` (`approve-load`), `rejected` (`reject-load`),
`empty` (delta with nothing to send). Batch step statuses: `planned`, `sent`, `verified`, `failed`. The controller keeps no
per-patient item in the state table.

### 11.3 Codes an operator can see
**Controller refusals** (stderr, exit 2): `RUN_ACTIVE`, `MIGRATION_DONE`, `MIGRATION_AWAITING_APPROVAL`, `NO_MIGRATION`,
`APPROVAL_IN_PROGRESS` (approval started; finish it with `approve-load`), `BAD_MANIFEST_SHA256`, `NO_RUN`, `BAD_ETL_RUN`,
`NOT_BUILDING`, `ETL_EXPORT_MISSING` (`run_N/demographicsmatch.csv` not in S3), `ETL_EXPORT_STALE` (the export is older
than the run's last staged batch), `ETL_RUN_NOT_NEWER` (a delta's ETL run is not newer than its baseline's), `BAD_LOAD_ID`, `BAD_APPROVER`, `NO_LOAD`,
`NOT_AWAITING_APPROVAL`, `LOAD_UNBALANCED`, `RUN_FAILED`, `RUN_NOT_AWAITING_APPROVAL`, `EMPTY_LOAD`,
`LOAD_FILE_MISSING <file>`, `BAD_REASON`, `NOT_RESUMABLE`, `NOT_ACTIVE`, `NOT_AGENT_UNAVAILABLE`, `RUN_FINISHED`; plus
`Controller not started: missing environment variable <NAME>` (exit 2).

**Load build refusals** (`status: build_refused=<CODE>`, log `load_refused ... file=`): `EXPORT_FILE_MISSING`,
`OBJECT_MISSING`, `GZIP_CORRUPT`, `CSV_PARSE`, `CSV_ENCODING`, `CSV_HEADER_MISSING`, `CSV_ROW_WIDTH`, `DUPLICATE_HEADER`,
`KEY_COLUMN_MISSING`, `EHR_HEADER_MISMATCH`, `EHR_SEGMENT_UNKNOWN`, `ATTACHMENT_COLUMNS_MISSING`,
`ATTACHMENT_HEADER_MISMATCH`, `APPOINTMENT_HEADER_MISMATCH`, `PATIENT_LIST_INVALID`, `MANIFEST_KEY_MISSING`,
`NO_BASELINE`, `BAD_FILE_NAME`, `RUN_NOT_READY`, `VOLATILE_COLUMN_MISSING` (an S01-S04 file without `Extraction Date`), or
an AWS error code / exception class name for a permanent AWS/IO error.

**Box load faults** (log `stage_load_retry` / `stage_load_failed ... code=`): `BOX_NOT_READY`, `BOX_TERMINATED`,
`BOX_BUSY`, `STALE_CLEANUP_FAILED`, `S3_COPY_FAILED`, `GUNZIP_FAILED`, `PYTHON_TOO_OLD`, `LOAD_FILE_SET`, `LOAD_FILE_SHAPE`,
`LOAD_FILE_ROWS` (landed rows differ from the file's), `LOAD_CONVERSION` (a PM value did not convert), `LOAD_INCOMPLETE`,
`LOAD_ROW_MISMATCH`, `STAGE_SCHEMA_DRIFT`, `STAGE_KEY_MISSING`, `STAGE_COLUMNS_MISSING`, other `STAGE_*`, `BUILD_FAILED`,
`SQL_FAILED MSG=<n>`, `SSM_<STATUS>` (e.g. `SSM_FAILED`), `SSM_INVOCATION_MISSING`, `SSM_WAIT_EXCEEDED`, `SCRIPT_TOO_LARGE`,
`BAD_PARAMS`, an AWS error code, or an exception class name for an unexpected error (log `stage_load_unexpected ...
code=<Class> at=<module>:<line>`; the attempt counts and the backoff applies).

**Bootstrap / delta planning** (log `bootstrap_failed ... code=`, `delta_planning_failed ... code=`; transient:
`delta_planning_deferred`, `result_deferred`): `NO_PATIENT_LIST`,
`NO_ARTIFACTS`, `BAD_WATERMARK`, `NO_SNAPSHOT_TABLES`, `NO_IDS_ARTIFACT`, `BAD_IDS`, `ARTIFACT_MISSING`,
`ARTIFACT_MISMATCH`, `STATUS_<status>`, the agent's error code, `PM_BASELINE_MISSING`, `PM_SNAPSHOT_MISSING`,
`PATIENT_LIST_MISSING`, `CHANGED_IDS_MISSING`, `BAD_GZIP`, `BAD_HEADER`, `BAD_ROW`, `DUPLICATE_ID`,
`BAD_SNAPSHOT_HEADER`, `BAD_SNAPSHOT_ROW`, `SNAPSHOT_NOT_SORTED`, `DUPLICATE_TABLE`, `BAD_IDS_HEADER`, `BAD_IDS_ROW`,
`BAD_OVERLAP`.

**Agent result codes** (controller log, agent `agent.log` `command command_id=... run_id=... kind=... status=failed code=...`): `BAD_PARAMS`,
`OUTSIDE_WINDOW`, `QUERY_FAILED` (with `source_code=PM_LIST_FAILED | PM_EXTRACT_FAILED | PM_SNAPSHOT_FAILED |
PM_COLUMNS_INCOMPLETE | PM_SNAPSHOT_UNSORTED | EHR_EXTRACT_FAILED | EHR_CHANGED_PATIENTS_FAILED | EHR_SERVER_TIME_FAILED |
...` in `agent.log`), `MANIFEST_CHANGED`, `NOT_UTF8` / `MISSING_COLUMNS` reported as `BAD_PARAMS` (manifest unusable), an
exception class name. Document item reasons: `REQUIRED_BLANK`, `ID_SCIENTIFIC_NOTATION`, `DUPLICATE_DOCUMENT_ID`,
`PATH_OUTSIDE_ROOT`, `NAME_PATH_MISMATCH`, `FILE_MISSING`, `FILE_EMPTY`, `FILE_TOO_LARGE`, `FILE_LOCKED`, `UPLOAD_FAILED`.
Agent start: `Agent not started: <CODE> <key>` (exit 2), `agent_not_started code=` / `agent_stopped code=` in the log.

### 11.4 Logs and rotation
- Controller: CloudWatch `/slh-migration/oregano-sync/controller` (90 days; ids, counts, codes, class names only); read it
  with `aws logs tail /slh-migration/oregano-sync/controller --since 1h --follow --profile slh-migration-deployer`
  (`SyncLogRead`; never executed).
- Agent: `%LOCALAPPDATA%\oregon_sync\agent.log`. Box scripts: `@@` markers only, surfaced as codes in the controller log.
- **Agent AWS key:** the admin creates a second key for `slh-migration-oregano-sync-agent`; the operator replaces
  `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` in `.env.config`, runs `4_stop.cmd`, deletes the STOP file, starts the
  agent (`schtasks /Run /TN "Oregon Sync Agent"`), runs `2_check.cmd`; then the admin deactivates and deletes the old key.
  The agent reads the secrets only at start, so the restart is required. Do it between runs (a stopped agent during a
  run only delays it; > 2 h makes it `agent_unavailable`).
- **PM / EHR passwords:** the same: change at the database side, update `PM_PASSWORD` / `EHR_PASSWORD`, restart, check.
- Box `sa`: fetched on the box from Secrets Manager at each load; rotation is the box stack's business (not confirmed).

### 11.5 Teardown (after cutover sign-off)
1. Admin: detach `AgentPolicyArn` from `slh-migration-oregano-sync-agent`, delete its access keys and the user (else
   `teardown-sync` refuses: "Nothing deleted: ... is still attached").
2. `.\deploy.ps1 -Action teardown-sync -Client oregano` (shows queue depths and images, asks to type the stack name).
   Deletes the queues (unprocessed messages lost), the ECR repository and its images, the service, task definition,
   roles, agent policy and **the log group** (G-11).
3. The state table `slh-migration-oregano-sync-state` is **retained** (deletion protection, `DeletionPolicy: Retain`):
   an admin deletes it once confirmed unneeded (a later `deploy-sync` fails "already exists" until then).
4. S3: `oregano/sync/`, `oregano/athena-loads/` and `oregano/extracts/` hold PHI and are not touched by any teardown:
   delete after sign-off (admin; the deployer cannot delete objects).
5. Box: drop `oregano_stage`. Client machine: `4_stop.cmd`, `5_uninstall.cmd`, delete the bundle folder and
   `%LOCALAPPDATA%\oregon_sync` (it holds `.env.config`).

---

### 11.6 Report queries through the agent (signed query packs, `run_report`)

Runs the counts-only report and audit queries (`sql/oregon_migration_queries/4_ehr_audit`, `5_ehr_reports`) on ONA0067
without RDP. EHR (Oracle) only for now; PM queries and patient-level queries (example rows, PM_E03, A3 / A5 lists) stay
manual on the box.

How it is protected: the agent runs only queries from a pack signed with our key (HMAC-SHA256), checks each file's SHA-256
and that it is exactly one SELECT / WITH statement, logs in read-only, refuses an output column that identifies a patient
(PID, MRN, DOB, names, SDID ...) or more than 200,000 rows, and runs `after_hours` queries only in its window. The agent can
read `query-packs/` but not write it; reports go to `sync/reports/<pack>/<report>/<command_id>.csv.gz`.

Once:
1. AWS (done 2026-11-27): agent user policy + boundary allow `s3:GetObject` on `migration/*/query-packs/*`.
2. Our machine: `py -m oregon_sync.tools.query_pack_tool make-key` (writes `%USERPROFILE%\.oregon_sync\query_pack.key`).
3. ONA0067 (RDP): install the agent package of 2026-11-27 or later; add `QUERY_PACK_KEY=<the key>` to
   `%LOCALAPPDATA%\oregon_sync\.env.config` (typed in the RDP session, never emailed); `2_check.cmd`; `3_install_task.cmd`.
4. Tell the client the agent will run the named report queries after hours, and send the change list of each pack.

Each time queries are added or changed - **query console** (desktop window, same steps without typing commands):
double-click `Query console.cmd` in the App folder (or `py -m oregon_sync.tools.query_console`). For a Start menu entry
with its logo that can be pinned to the taskbar: `py -m oregon_sync.tools.make_console_shortcut` once, then Start >
"Oregon Query Console" > right-click > Pin to taskbar. Pipeline strip
1 Queries (built-in SQL editor, live read-only check, `+ New report` takes the next free Q id) > 2 Build (next version
suggested; click "Runs" to make a query daytime) > 3 Publish (to the bucket picked at the top) > 4 Run (pick several reports;
they run one after another, each failure reported on its own) > 5 Results (CSV list with row counts, Open CSV / folder).
Ping / Deep check light at the top. Profile + bucket are remembered in `%USERPROFILE%\.oregon_sync\query_console.json`; a
history of what was sent (no data) in `query_console_history.jsonl` next to it. Publish and Run ask for confirmation.

Same steps from the command line:
```
py -m oregon_sync.tools.query_pack_tool build --version 20261127.1 --daytime A0,A1,A4     # prints the change list
py -m oregon_sync.tools.query_pack_tool publish --version 20261127.1 [--profile <admin profile>]
py -m oregon_sync.tools.query_pack_tool run --report Q5 [--pack 20261127.1] [--wait 3600]  # CSV -> query_results/<date>/
```
Report ids: `Q1`-`Q5`, `E1`, `E2`, audits `A1`, `A2`, `A9`, or `A12C` style when a file holds several queries (A0A-A0E ...).
Agent refusals (`run` prints them): `OUTSIDE_WINDOW`, `PACK_NOT_CONFIGURED` (no key on the box), `PACK_NOT_FOUND`,
`PACK_SIGNATURE_INVALID` (wrong key or tampered), `PACK_FILE_CHANGED`, `REPORT_NOT_IN_PACK`, `QUERY_NOT_READ_ONLY`,
`REPORT_IDENTIFIES_PATIENTS`, `REPORT_TOO_MANY_ROWS`, `QUERY_FAILED`. If `run` times out the command stays queued; the
agent may be stopped or the query still running.

**Patient-level reports (agent 3.7.0, 12/17).** A report that must return patient identifiers (MRN, PM id, document id) -
e.g. real example charts for a client call - goes in `sql/oregon_migration_queries/8_ehr_patient_level/L<n>_*.sql` (EHR).
`build` signs it with `patient_level: true` and the agent's 1,000,000-row ceiling (the 5,000 cap was removed 12/18 for the CRN file). The agent skips the identifier check for that query only,
and uploads it under `sync/extracts/<pack>/<report>/` (the patient-data prefix), never `sync/reports/`. `run` saves it only
under `%USERPROFILE%\oregon_work\query_results\<date>` (`--phi-results`); a folder inside the project is refused and
nothing is saved. Every other report keeps `REPORT_IDENTIFIES_PATIENTS`. An agent before 3.7.0 refuses a whole pack that
holds a patient-level entry (`PACK_INVALID`): update the agent first, then publish the pack. Ask the project owner before
each patient-level run; the SQL itself has no patient data and is committed like any other query. First one: `L1`
(call examples: #3 appends with the real addendum link, D5 typed notes, #13 unsigned / on hold).


**Is the agent running?**
- On ONA0067: the tray icon next to the clock (green waiting, blue running a command, amber last command failed, red AWS not
  reachable, grey starting / stopping; hover for details; right-click: Open log folder, Stop agent). No icon = not running.
- From our machine: `py -m oregon_sync.tools.query_pack_tool health [--deep] [--profile slh-oregano-agent]` sends `ping`
  and prints version, uptime, free disk, window, pack key and (with `--deep`) EHR and PM checks; "NOT ANSWERING" within 90 s
  means stopped, signed out or restarted. One AWS user does both sides: `slh-migration-oregano-sync-agent`
  (policy `aws/sync-agent-user-policy.json` = agent + our operator rights; boundary `aws/sync-agent-boundary-policy.json`),
  configured here as profile `slh-oregano-agent`.
- The agent runs only while its Windows session exists: after logging on, close the RDP window (disconnect), do not sign out.

### 11.7 Stage 2 clinical extract without the controller (`clinical_extract_tool`)

The controller service is not deployed, so Stage 2 sends the agent's existing `extract_ehr` command straight from this PC:

```
py -m oregon_sync.tools.clinical_extract_tool plan   --run-id clin20261202 --crn <Run18>\clientrecordnumber.csv [--batch-size 500] [--limit 50]
py -m oregon_sync.tools.clinical_extract_tool send   --run-id clin20261202 [--max-batches N] [--wait 3600]
py -m oregon_sync.tools.clinical_extract_tool status --run-id clin20261202
py -m oregon_sync.tools.clinical_extract_tool retry  --run-id clin20261202
py -m oregon_sync.tools.clinical_extract_tool fetch  --run-id clin20261202 --out <secure work folder>
```

- Patients = the `Legacy Patient ID` rows of the Stage 1 Clientrecordnumber file; one batch = up to 500 PM ids; S00-S08.
- Batches run one at a time inside the agent's night window; OUTSIDE_WINDOW stops the send and leaves the batch pending.
  A batch with no answer within `--wait` stays `waiting`; the next `send` collects it first (never sent twice).
- The ledger (`%USERPROFILE%\.oregon_sync\extracts\<run>\ledger.json`) holds the PM ids and S3 keys - it stays on this PC.
- `fetch` needs the IAM statement `OperatorReadClientFolder` (read `migration/Oregon/*` in both buckets) from `aws/sync-agent-user-policy.json`.
  Files are verified by SHA-256 against what the agent reported.
- The fetched files and the athena files built from them are PHI: secure work folder only, never Drive or email; delete the
  local copies after the athena Preview upload.

### 11.8 Agent time limits (`COMMAND_TIMEOUT`)

Every EHR command runs under limits set by its kind (`handlers.Limits`); the timeout applies to each database round trip,
the budget to the whole command, and no call may run past the budget:

| Command | Call timeout | Attempts (transient faults) | Total budget |
|---|---|---|---|
| `extract_ehr` (one batch, ~20 s normally) | 5 min | 2 | 30 min |
| `run_report`, light (default) / `snapshot_ehr_mark` / `changed_ehr` | 5 min | 2 | 10 min |
| `run_report`, query marked `heavy` in the pack | 30 min | 1 | 45 min |
| `ping deep=true` | 1 min | 1 | 2 min |

- A time limit answers `failed` with `error_code=COMMAND_TIMEOUT` and deletes the command - it is not retried (the same
  query would time out again). An extract also stops its remaining queries and lists `failed_queries` in `data`.
- `QUERY_FAILED` from an extract now lists `failed_queries` too.
- Heavy reports: `query_pack_tool build` marks `DEFAULT_HEAVY` (A2, A3, A5, A7, A8, A10, A11, Q5 - full passes over
  DOCUMENT / MEDICATE / PROBLEM / observations) unless `--heavy` is given. The `heavy` key is written only when true, so a
  pack without heavy queries still reads on an agent older than these limits; a pack with one needs the new agent.
- Manual runs of `ehr_bridge/clinical_extract.py` keep the 60 min call timeout and 4 attempts.
- A report that keeps hitting `COMMAND_TIMEOUT` as a light query: rebuild the pack with it in `--heavy`, or run it in
  SQL Developer.

### 11.9 Agent updates from S3 (`agent_release_tool`, `update_agent`)

New agent code reaches ONA0067 without RDP: we build a signed release, publish it to S3 and send `update_agent`; the agent
installs it next to the running version, checks it, answers, and restarts on it. The launcher rolls back if it does not start.

Versions - one number, semantic `MAJOR.MINOR.PATCH`, in `oregon_sync/agent/version.py` (`AGENT_VERSION`):

| Change | Bump | `build --bump` | Example |
|---|---|---|---|
| Feature addition (new extract, new command, new capability) | MAJOR | `feature` | 2.4.1 -> 3.0.0 |
| Minor enhancement (better message, new option, tuning) | MINOR | `enhancement` | 2.4.1 -> 2.5.0 |
| Bug fix | PATCH | `fix` | 2.4.1 -> 2.4.2 |

- The release version is the agent version (no separate numbers). The installed agent before self-update is "1"; this
  package (documents + self-update + time limits) is **2.0.0**. Query packs keep their own `YYYYMMDD.N`.
- Shown everywhere: `agent.log` (`agent_started ... version=2.0.0 release=root`), tray tooltip (`Oregon Sync Agent v2.0.0`),
  `ping` (`data.agent_version`; `data.release` = the folder: `root` or the release), `health` (`agent 2.0.0 (release
  folder: root)`), `launcher.log` (`launcher_started root_version=2.0.0 current=root`), the bundle README and MANIFEST.txt.
- History: `oregon_sync/agent/CHANGELOG.md`, newest first. `build --bump ... --note "one line" --details-file notes.md`
  adds `## <version> - <date> - <bump>`, the note, then the details (markdown: `### Added / Changed / Fixed / Removed /
  ETL builder / Deploy / Verified`, no `#` / `##` lines). Write the details for every release - what changed, the
  before / after, deploy steps and what was verified. `build --bump` also rewrites `version.py`; commit both with the
  release.
- Order is numeric (2.10.0 > 2.9.3). The agent refuses anything not newer than what it runs (`VERSION_NOT_NEWER`): a
  release folder runs its folder name, the root bundle its own `AGENT_VERSION`.

How it is protected and what can go wrong:
- The release (`agent.zip` = the `build_agent_bundle` zip, `release.json`, `release.sig`) is signed with the query pack key
  (HMAC-SHA256 over `agent-release\n` + `release.json`: a query pack signature can never pass as a release). The agent
  verifies the signature before it downloads the zip, then the zip SHA-256 and size, then every extracted file against the
  manifest (zip members must sit under `oregon_sync_agent/`; `..`, absolute paths, drives, extra or missing files refused).
- A version is immutable (build and publish refuse an existing one; build also refuses one older than a release already in
  `dist/agent_releases`), and the bundle's `version.py` must name the version being built.
- S3: `s3://<bucket>/migration/Oregon/query-packs/agent-releases/<version>/` - under `query-packs/`, so **no IAM change is
  needed**: the user's existing grants already allow PutObject + ListBucket there (publish, and its immutability check) and
  the agent's GetObject on `query-packs/*` (download). `agent-releases` (and a semver) is never a pack version, so
  `run_report` can never read a release as a pack.
- Install: `C:\oregon_sync_agent\versions\<version>\` (e.g. `versions\2.0.1\`) + a copy of the running `agent_config.json`;
  `pip install --user -r requirements.txt` only if `requirements.txt` changed (15 min limit); then
  `python -m oregon_sync.agent.main selfcheck` in the new folder (imports, config, secrets, runtime wiring; 3 min limit).
  Only then `current.json` (`{"current": <new>, "previous": <old or null = root bundle>}`) is switched atomically.
- The agent sends the `update_agent` result (journaled first, so a redelivery is answered, not re-run), stops
  (`agent_stopped reason=UPDATE`, exit code 3), and the launcher starts the new version. No `agent.started` marker within
  180 s, or an exit before it = `update_rolled_back` in `%LOCALAPPDATA%\oregon_sync\launcher.log`: `current.json` goes back
  to the previous version and that one is started. The root bundle folder is never changed by an update.
- Not undone by a rollback: packages pip installed into the user profile (shared by all versions).
- Settings after an update live in `versions\<current>\agent_config.json` (`2_check.cmd` checks the current version).

Once - RDP to ONA0067 (the updater itself has to arrive the old way; this installs 2.0.0 as the root bundle):
1. AWS: nothing to change (see S3 above).
2. Build the bundle (`py -m oregon_sync.build_agent_bundle`; README first line `Agent version 2.0.0`), copy the zip,
   `4_stop.cmd`, unpack over `C:\oregon_sync_agent` (keep `agent_config.json`), `setup.cmd` only if `requirements.txt`
   changed.
3. Run **`3_install_task.cmd` again**: the task (and the Run-key fallback) now starts `pythonw -m oregon_sync.agent.launcher`.
4. `QUERY_PACK_KEY` must be in `%LOCALAPPDATA%\oregon_sync\.env.config` (without it `update_agent` answers
   `UPDATE_NOT_CONFIGURED`). Delete `STOP`, `schtasks /Run /TN "Oregon Sync Agent"`; `launcher.log` shows
   `launcher_started root_version=2.0.0 current=root` and `agent_running release=root`; `health` shows
   `agent 2.0.0 (release folder: root)`.

Optional, same day: build the 2.0.0 release too (`build --current`) so the release zip of what runs is archived in
`dist/agent_releases/2.0.0/`. Do not publish or `update` to it: the box already runs 2.0.0 (it would answer
`VERSION_NOT_NEWER`).

Each update - from our machine (example: a bug fix after 2.0.0):
```
py -m oregon_sync.tools.agent_release_tool build   --bump fix --note "S11 copy retries a locked file"   # -> 2.0.1
py -m oregon_sync.tools.agent_release_tool publish --version 2.0.1 --profile slh-oregano-agent [--bucket slh-rpa]
py -m oregon_sync.tools.agent_release_tool update  --version 2.0.1 --profile slh-oregano-agent [--wait 900]
py -m oregon_sync.tools.query_pack_tool health --deep --profile slh-oregano-agent   # "agent 2.0.1 (release folder: 2.0.1)"
```
`build` prints `release 2.0.1 (fix): ...` and reminds to commit `version.py` + `CHANGELOG.md` (put back if the build
fails). `--bump enhancement` / `--bump feature` for the other levels; `--note` is required (one line). `build --current`
builds the version already in `version.py` without a bump. `update` prints `agent updated 2.0.0 -> 2.0.1 (pip: no)` and then
waits (up to 5 min) until `ping` reports `agent_version` 2.0.1. Refusals: `VERSION_NOT_NEWER`, `BAD_PARAMS` (not
`MAJOR.MINOR.PATCH`), `UPDATE_NOT_CONFIGURED`, `RELEASE_NOT_FOUND`, `RELEASE_SIGNATURE_INVALID` (other key or tampered),
`RELEASE_INVALID`, `RELEASE_ZIP_CHANGED`, `RELEASE_FILE_CHANGED`, `RELEASE_UNSAFE_PATH`, `UPDATE_CONFIG_MISSING`,
`UPDATE_PIP_FAILED` / `UPDATE_PIP_TIMEOUT`, `UPDATE_SELFCHECK_FAILED` / `UPDATE_SELFCHECK_TIMEOUT`. After any refusal the
old version keeps running and nothing is switched. A transient S3 fault (or a download over 10 min) keeps the command
queued; it is retried.

Rollback:
- Automatic: see above. `health` then reports the previous version and folder; `launcher.log` names the reason
  (`EXIT_<code>` or `NO_START_IN_180S`). Fix, then `build --bump fix` and publish that (versions are never reused or
  lowered: going back to old code means a new, higher version).
- By hand on the box (RDP): `4_stop.cmd`, edit `C:\oregon_sync_agent\current.json` to the wanted `current` (or delete it
  to run the root bundle), delete `STOP`, `schtasks /Run /TN "Oregon Sync Agent"`.
- The launcher in the root folder only changes with an RDP install (steps 2-3 above).
- Not verified on ONA0067 yet: Task Scheduler keeping the launcher's child running, `pythonw` exit codes through the
  launcher, the detached launcher start when the agent was started by hand. Try the first update during the day and watch
  `launcher.log` over RDP.

## 12. Known gaps and deferred items

Found while writing or updating this runbook (the code does not support what an operator needs, or behaves differently):
- **G-1** Appointment key timing (D-1): after a composite-keyed L001, populating `Appointment Record Number 1` makes every
  later delta `key changed since baseline` for appointments (refused, carried); no automated re-baseline exists
  (`MIGRATION_DONE`). Tested and documented by the controller work; a business decision, not a bug.
- **G-3** `deploy.ps1 -Action sync-run`, `aws logs tail` and the ECR push are written but never executed; the
  network-configuration JSON and the one-off log stream name follow the AWS CLI documentation only.
- **G-5** Closed: `SYNC_INTERVAL_HOURS` is set from the stack parameter `SyncIntervalHours` (default 24, 1..168).
- **G-6** A dry run cannot be isolated: staging database fixed to `oregano_stage`, one client code, one state table; the
  deployer has no `s3:DeleteObject` for clean-up; the load counter is not reset.
- **G-7** One command longer than 7,200 s while others are queued marks the run `agent_unavailable` (exit 3, ECS
  restart) until its result arrives (ledger, Task 4.3).
- **G-8** The first delta starts on the next tick after the migration approval (no delta run yet); import L001 into
  athena before approving L002, or `pause-schedule` before approving L001.
- **G-9** `2_check.cmd` shows a class name (`ClientError`) for AWS refusals, not the AWS error code.
- **G-10** `provider_worksheet.csv`, `clinical/EHR_S00_patient_scope.csv` and the lookup outputs
  `clinical/EHR_S05_vitals_B.csv` / `clinical/EHR_S06_social_history_B.csv` are copied to `approved/` of the full load
  though they are not import files (ledger M5 minor).
- **G-11** `teardown-sync` deletes the controller log group (HIPAA audit trail) - consider `Retain` (ledger 3.1 minor).
- **G-13** Not confirmed: an Oracle 11g XE image for the docker tests and the dry run.
- **G-14** The `ping` result's `free_gb` is not logged or shown anywhere (C-8).
- **G-15** A full-snapshot delta re-extracts every listed patient: about the Phase 1 volume of PM/EHR reads, and as a
  delta it is not limited to the extraction window - start it at night.
- **G-16** The excluded-patient filter uses the current demographicsmatch export: clinical rows and documents already
  delivered for a patient the ETL excludes later stay in athena.
- **G-17** A crash part-way through `approve-load`'s copies followed by `reject-load` leaves files of a rejected load under
  its `approved/` folder: deliver only the files of an approved load (ledger M6 minor).
- **G-18** PM files depend on the ETL run's date (future/history split, policies terminated before `GETDATE()`); not a
  defect, but a delta's PM counts reflect the day its ETL ran (section 8).
- **G-19** The synthetic e2e harness emulates the S00-S09 queries in Python (`make_synthetic_source.ehr_outputs`): same
  headers (a test parses the query files), simplified row rules; only the docker test runs the real queries.
Resolved since the first version of this runbook: the `Extraction Date` re-send (row hashes leave it out, `791bab5`), the
deployer's log-read and ECR-push rights and a documented way to run one-off commands (`3167217`), the missing schedule
switch (`1892e14`); G-2, G-4 and G-12 were removed.
Deferred minors from the build ledger that an operator can hit (de-duplicated):
- Agent: one unpaired surrogate aborts a whole PM extract (strict UTF-8); PM transient classification weak and EHR
  `QueriesFailed` never transient (C-5); `work_dir` and local paths may not contain `tsclient`; the Run-key line breaks on
  `& | < > ^` in the bundle/python path; a leftover HKCU Run value can sit next to a working task (the lock makes it
  harmless); no startup retry if VPN/AWS is down at logon; `cmd /c start` flashes a console; boto3 clients never closed;
  `receive` does not pass `VisibilityTimeout` (the queue's 900 s applies); a handler that keeps raising connection errors
  is redelivered until the DLQ (5 receives); a DOCUMENT_ID literally `row-7` is indistinguishable from the fallback ref.
- Attachments: trailing dot/space path components pass the lexical gate (caught by the resolve check); device names
  (`CON`, `NUL`, ...) end as `FILE_MISSING`; a malformed manifest CSV raises a raw `csv.Error`; attachment rejects repeat
  on every batch (the controller does not sum them).
- Preflight: the encryption line is FAIL even with `--pm-allow-unencrypted`; a session error prints a traceback instead
  of a FAIL line.
- Controller: a bad patient file on restart crash-loops with exit 1; bootstrap re-sends share one timer; a timed-out
  re-send rebuilds params from the current patient ids; `StaleState` on `resume` / `fail-run` / `approve-load` exits 1,
  not 2 (repeat the command); a crash between `put_batch` and the run write can leave a run `agent_unavailable` after the
  agent answered (`controller resume`); `ImageTag` default `latest` on a mutable repository; the deploy guard covers EC2
  replacements only (not a queue replacement); no population check for delta loads; delta runs do not update patient
  states; removed patients are re-extracted (nothing found, staging rows deleted); scheduled deltas have no attachments
  step; an L001 approved by a controller older than M6 must be approved once more so the `last_load` mark is written
  (`etl/RUNBOOK.md`).
- Staging / box: polling without jitter, throttling not retried; `LOAD_INCOMPLETE` wording after COMMIT; a visit moved to
  a patient outside the batch disappears until that patient is re-batched; character fidelity not counted (check D-6); staging
  tables created before the index change get no owner indexes; no extract-format version marker; EHR rows with an empty
  `Client Record Number 1` accumulate; the run-level `_columns.csv` on the box is never removed; invalid UTF-8 surfaces as
  `BUILD_FAILED TYPE=UnicodeDecodeError`; a NUL between an unquoted CR and LF yields `LOAD_FILE_SHAPE`.
- Loads: EHR date time zone vs PM `ApptStart` unknown; PM facility vs EHR location names may never match (check D-11); a
  re-extract of extracts older than `13fbdc1` is required (check D-13); deleted clinical entries not detected (D-6).
- ETL tests: 3 tests of `etl/tests` fail only under `-W error` (pre-existing, `PytestUnraisableExceptionWarning`).
- Found by the last review and NOT fixed (no further fix wave was run):
  - **Start the ETL only when `status` shows `status=building ... waiting_for=etl-done`.** `etl-done` compares the export's
    upload time with the last staged batch; an ETL started while the run was still `loading` and uploaded afterwards
    passes that check although patients of the late batches are missing from the export.
  - **Check `status --run R` for `invalid_pm_ids=` before every `approve-load`.** Patients whose PM PatientId (after
    trimming) is longer than 20 characters or contains anything outside `A-Za-z0-9-` get no EHR rows and no documents; the
    count is shown only in `status` and the log, not in `reconciliation.json` or the `approve-load` output. Fix the ids at
    the source, then `sync-now --full-snapshot`.
  - `deploy.ps1 -Action sync-run` with a blank `-Command " "` is not refused and could start a second controller loop
    beside the service. Always pass a sub-command; stop a stray task with `aws ecs stop-task`.
  - A transient S3 error on one read during delta planning exits the controller with code 1; ECS restarts it and the
    planning repeats cleanly (nothing was persisted).
  - A failed delta run is replaced by the next scheduled cycle or `sync-now`; `resume` on the old run then answers
    `NOT_ACTIVE`. Resuming a failed delta is optional (marks only move on approval).
- `Plans/2026-11-23-oregon-migration-sync-app.md` is the historical plan: where it differs from this runbook (per-patient
  `PATIENT#` items, the `uploaded` step status, HASHBYTES fingerprints, the `#ids` temp table, keyring secrets, the ETL
  run by the controller, row hashes in a SQL table), this runbook and the code are current.

## 13. Documents to S3 and the athena Documents file (`extract_documents`, `documents_tool`)

Attached document files (scans, PDFs, images - `ML.EXTREFERENCES`, query `EHR_S11_attached_files`) are copied **as they
are** from the client file shares to S3 by the agent, verified in S3, and listed in the athena Documents import file
(`Document Link = s3://<bucket>/migration/Oregon/sync/documents/<sha[:2]>/<sha><ext>`). No conversion (user decision
2026-11-27): formats athena does not accept (DOC/DOCX/TXT/RTF, ...) are reported, not uploaded. The controller is not
deployed, so this runs from this PC with `documents_tool` (same ledger and send loop as 11.7).

### 13.1 What decides which files go

- **Patients**: the PM ids you plan (e.g. the 100 validation patients, `sample_patients.csv`, column `pm_id`).
- **Practice ownership**: a document goes only when its owner (`DOCUMENT.USRID`) **or** signer (`DOCUMENT.PUBUSER`) is in
  the client's user list - `etl/ref/oregano/ona_user_pvids.csv` (one column `PVID`, 400 users incl. 315 inactive, from Q6
  2026-12-02; IDs only, never names). The agent bundle ships it as `ref/ona_user_pvids.csv`; the runner binds it into the
  `ona` CTE of S09 / S11 (`PVID IN (SELECT TO_NUMBER(COLUMN_VALUE) FROM TABLE(:ona_pvids))`). No IDs are written into the
  SQL files: in SQL Developer the placeholder `PVID IN (NULL)` stays (practice_owned `UNCONFIRMED`, nothing excluded).
  The agent **refuses** `extract_documents` with `USER_LIST_MISSING` when the list is not in its bundle.
  To change the list: replace the CSV (PVID column only), rebuild and ship the agent package. Manual runs of
  `clinical_extract.py` bind it with `--user-pvids etl\ref\oregano\ona_user_pvids.csv`.
- **Document rules** (S09, unchanged): signed only, mapped category; `include_flag` not `Y` -> `excluded` (not touched).
- **File checks on ONA0067** (`agent/sources/document_files.py`), first failing rule wins:

| Reason | Meaning | Status |
|---|---|---|
| `FILE_REF_NOT_SUPPORTED` | web link, device path, drive / relative path outside the roots | rejected |
| `PATH_OUTSIDE_ROOT` | UNC path not under a configured root, or with `..` / `:` in it (never opened) | rejected |
| `UNSUPPORTED_FORMAT` | not PDF / TIF / TIFF / BMP / PNG / JPG / JPEG / GIF | rejected |
| `FILE_MISSING`, `FILE_EMPTY` | not there / 0 bytes | rejected |
| `OVER_SIZE_LIMIT` | > 50 MB (athena limit) | rejected |
| `PAGE_COUNT_UNREADABLE` | pages cannot be counted (corrupt, password-protected PDF) | rejected |
| `OVER_PAGE_LIMIT` | > 175 pages (athena limit) | rejected |
| `FILE_LOCKED`, `FILE_READ_TIMEOUT` | cannot be read / copy took > 5 min | failed (re-run the batch) |
| `UPLOAD_FAILED` | S3 refused permanently | failed |

Each accepted file is copied to the agent's work folder (size guard + 5 min per file), its pages counted there, uploaded to
its content-addressed key and the local copy deleted. A file referenced by two documents is uploaded once and listed twice.
The S11 query has its own limits (`DOCUMENT_LIMITS`: 5 min per call, 2 attempts, 30 min per batch).

### 13.2 Once on ONA0067

1. Install the agent package that contains `extract_documents` (it ships `pypdf` and `pillow`: run `setup.cmd` again).
2. Share roots: the bundle ships `ref/document_roots.txt` (from `etl/ref/oregano/document_roots.txt`): every
   `\\server\share` the attached-file references use (EHR_A8 Query D 2026-11-27, 55 roots, both NSCIMS01 names). A file
   outside every root is never opened (`PATH_OUTSIDE_ROOT`). Roots are probed only when a batch's files use them and the
   answer is kept 15 min; a root that is not reachable fails only its files (`failed` / `ROOT_UNAVAILABLE`; re-run the
   batch later), the rest continue. To add a share: edit the file and ship a fix release (`agent_release_tool build
   --bump fix`) - no RDP. `document_roots` in `agent_config.json`, when set, replaces the bundled list (leave it out).
3. Confirm the Windows account that runs the agent can read a sample file on every root (`ehr_bridge/file_access_test.py`),
   then `6_restart.cmd` and `2_check.cmd`.

### 13.3 Run for a patient list (the 100 validation patients first, to `slh-rpa-intg`)

```
py -m oregon_sync.tools.documents_tool plan   --run-id docval20261203 --ids-file <validation folder>\sample_patients.csv
py -m oregon_sync.tools.documents_tool send   --run-id docval20261203 [--max-batches 1] [--wait 3600]
py -m oregon_sync.tools.documents_tool status --run-id docval20261203
py -m oregon_sync.tools.documents_tool retry  --run-id docval20261203          (failed batches back to pending, then send)
py -m oregon_sync.tools.documents_tool fetch  --run-id docval20261203 --out <secure work folder>\docval20261203
py -m oregon_sync.tools.documents_tool verify --run-id docval20261203 --out <secure work folder>\docval20261203
py -m oregon_sync.tools.documents_tool build  --run-id docval20261203 --out <secure work folder>\docval20261203 ^
       --bucket slh-rpa-intg --placeholder-identity          (test build; for athena: --identity-name <name>)
py etl\validate_load.py <secure work folder>\docval20261203\athena
```

- Batches of 25 patients (`--batch-size`, max 500), one at a time, inside the agent's night window (OUTSIDE_WINDOW stops
  `send`, the batch stays pending). A batch with rejected files answers `partial` and is recorded `done`.
- `fetch` downloads the per-batch metadata parts (`<batch>/documents.csv.gz`, all S11 columns + `s3_key, sha256, size,
  pages, status, reason` - **PHI**) and checks their SHA-256.
- `verify` HEADs every uploaded document once (16 in parallel): size and SHA-256 must match; result
  `%USERPROFILE%\.oregon_sync\extracts\<run>\verify.csv` (keys only, no PHI). Needs `s3:GetObject` on the documents
  prefix - the operator statement `OperatorReadClientFolder` (11.7) covers it.
- `build` writes `athena\documents\Documents_0001.csv ...` (split every 50,000 rows, `--max-rows`), `exceptions.csv`
  (`src_document_id, src_extref_id, status, reason` - no PHI) and adds `documents` to `athena\reconciliation.json`:
  `rows = delivered + excluded + rejected + failed + missing + mismatch + date_invalid + category_missing`. A row is
  delivered only if uploaded, verified in S3, dated `MM/DD/YYYY HH24:MI` not in the future, and categorised.
- **Identity Name** (the name athena gives our S3 access in its vault) is not known yet: `--placeholder-identity` writes
  `PLACEHOLDER-NOT-FOR-ATHENA` and prints `TEST BUILD` - never send such a file to athena. With the real name use
  `--identity-name`.
- **Department** is the EHR location name as it is: `etl/ref/oregano/department.csv` is still empty, so the validator
  prints `DEPARTMENT_CROSSWALK_EMPTY` once (warning). Fill the crosswalk before the athena load.
- Review `exceptions.csv` counts per reason with the client before the full run (most common expected: DOC/DOCX/TXT
  `UNSUPPORTED_FORMAT`, web links / drive paths `FILE_REF_NOT_SUPPORTED`).

### 13.4 athena's read access (IAM user for the import team)

1. AWS admin: create IAM user `slh-migration-oregano-athena-import` (no console), attach `aws/athena-import-read-policy.json`
   (GetObject on `migration/Oregon/sync/documents/*` and ListBucket on that prefix in `slh-rpa-intg` and `slh-rpa`;
   HTTPS only; nothing else). If either bucket uses SSE-KMS (the repo does not define them; check the bucket's default
   encryption), add `kms:Decrypt` on that key only.
2. Create one access key and hand it over **only through the channel the athena Imports PM names** - never email, chat or a
   file in the repo. Ask athena for the Identity Name they register it under; that value goes into `--identity-name`.
3. Pilot: one Documents file built from the validation run in `slh-rpa-intg` -> athena test import.
4. Full run: plan all patients (`--crn <Run>\clientrecordnumber.csv`), switch the agent's bucket to `slh-rpa`
   (`agent_config.json`, 6_restart) and use `--bucket slh-rpa` for fetch / verify / build, outside clinic hours.
5. After athena confirms the load: **deactivate and delete** the athena access key; keep the IAM user disabled until
   cutover is signed off, then delete it.
