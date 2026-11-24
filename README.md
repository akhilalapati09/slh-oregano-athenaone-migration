# Oregon migration sync

Migrates a client's practice-management database (athenaPractice, SQL Server) and EHR (athenaFlow, Oracle 11g) into athena
import files: first one full migration load, then delta loads with only new or changed rows until cutover.

**Status (2026-11-23):** built and reviewed in code; about 1,520 unit and in-memory tests pass. **Nothing has been run against a
real SQL Server, Oracle, AWS account, the staging box or the client machine.** Treat first use as a staged test and follow the
runbook's first-run checklist.

## Where to start

| You want to | Read |
|---|---|
| Run it, deploy it, install the agent, approve loads | [`Plans/oregon-sync-runbook.md`](Plans/oregon-sync-runbook.md) - operator runbook, open decisions, first-run checklist, known gaps |
| See how the client-side agent works | [`docs/agent-workflow.md`](docs/agent-workflow.md) - UML diagrams (Mermaid) |
| Deploy or change the AWS stack | [`aws/README.md`](aws/README.md) |
| Run the ETL on the staging database, per cycle | [`etl/RUNBOOK.md`](etl/RUNBOOK.md) - "Sync staging run" and "Delta cycle" |
| Know what was found in the source systems | [`Plans/2026-11-23-oregon-sync-M0-findings.md`](Plans/2026-11-23-oregon-sync-M0-findings.md) |
| See the original plan (historical; the runbook and code are current) | [`Plans/2026-11-23-oregon-migration-sync-app.md`](Plans/2026-11-23-oregon-migration-sync-app.md) |

## How it works

```
Client machine (ONA0067, RDP session)              AWS us-east-1
+------------------------------+   443 outbound   +---------------------------------------------------------+
| agent                        | ---------------> | SQS commands / results (+ DLQs)                         |
|  PM  (SQL Server, SELECT only)|  long-poll cmd   | S3  <client>/sync/<run>/...   (agent can only PutObject) |
|  EHR (Oracle 11g, read-only)  |  PutObject       | controller (ECS Fargate) -- DynamoDB state              |
|  document drop folder         |  send result     |      | SSM                                               |
+------------------------------+                  |      v                                                  |
                                                  | staging box (SQL Server): oregano_stage                 |
                                                  |      operator runs the ETL -> S3 <client>/extracts/     |
                                                  | controller builds S3 <client>/athena-loads/<load>/      |
                                                  |      operator: approve-load -> .../approved/            |
                                                  +---------------------------------------------------------+
```

1. **Extract.** The controller sends commands over SQS; the agent reads PM and EHR read-only, uploads gzip CSV files to S3 with
   a verified SHA-256, and reports counts and codes. Nothing in AWS connects into the client network.
2. **Stage.** The controller loads each verified batch into the staging database on the box.
3. **ETL (operator).** The existing, signed-off ETL runs against the staging database: `python etl/run_etl.py oregano --src-db
   oregano_stage`, then `etl-done --etl-run N`.
4. **Build the load.** The controller writes the athena files, row-hash manifests and a counts-only `reconciliation.json`.
5. **Approve (operator).** Nothing is delivered without `approve-load`. Delivery to athena itself is manual.
6. **Deltas.** Every 24 hours (configurable) or on `sync-now`, the controller finds the patients touched since the last cycle,
   re-extracts only those, and builds a load with only new or changed rows.

## Repository layout

| Path | What it is |
|---|---|
| `oregon_sync/common/` | Message protocol and S3 key builders shared by agent and controller |
| `oregon_sync/agent/` | The agent: polling loop, journal, uploader, command handlers, PM / EHR / attachments readers, CLI |
| `oregon_sync/build_agent_bundle.py` | Builds the install package for the client machine (`dist/oregon_sync_agent/`) |
| `oregon_sync/controller/` | The controller: service loop, planner, staging loader, load builders (full and delta), scheduler, operator commands, Dockerfile |
| `oregon_sync/tools/`, `oregon_sync/tests/` | Synthetic source generator and the container end-to-end test (needs Docker) |
| `ehr_bridge/` | Existing EHR extraction tools the agent reuses, and `preflight.py` for the client machine |
| `sql/oregon_migration_queries/` | The signed-off PM and EHR queries |
| `etl/` | The existing ETL (operator tool), plus `sql/stage/` for the staging database |
| `aws/` | CloudFormation stack, IAM policies, `deploy.ps1` |

## Commands

Agent (on the client machine, from the bundle folder):

```
py -m oregon_sync.agent.main check --config agent_config.json     # PASS / FAIL lines only
pythonw -m oregon_sync.agent.main run --config agent_config.json  # normally started by the logon task
```

Controller (one-off ECS tasks; see the runbook for how to run them):

```
start-run --phase migration|delta      status [--run R]           etl-done --etl-run N
approve-load L001 --by NAME            reject-load L001 --by NAME --reason CODE
sync-now [--full-snapshot]             pause-schedule / resume-schedule --by NAME
resume [--run R]                       fail-run [--run R] --reason CODE
```

## Tests

```
py -B -W error -m pytest oregon_sync ehr_bridge/tests aws/tests -q -p no:cacheprovider
py -B -m pytest etl/tests -q -p no:cacheprovider
```

Development environment (ETL runner, monitor app, tools, tests): `py -m pip install -r requirements-dev.txt`.

**Dependency check** (deptry, also run by the test suite): every import must be declared in the requirements file of
the component that uses it - `oregon_sync/agent/requirements.txt`, `oregon_sync/controller/requirements.txt`,
`ehr_bridge/requirements.txt`, or `requirements-dev.txt` for the workstation code and the tests.

```
py -m oregon_sync.tools.check_deps              # all components; exit code 1 when an import is not declared
py -m oregon_sync.tools.check_deps agent        # one of: agent, controller, ehr_bridge, workstation
```

Tests marked `docker` need local SQL Server and Oracle containers and skip without them; they have never been run.

## Rules this code keeps

- Read-only on the client's databases: SELECT statements only, nothing created on the source.
- No patient data and no secrets in logs, messages, CLI output or object names: counts, codes and ids only.
- The agent's AWS key can write to its S3 prefix and use its two queues; it cannot read, list or delete in S3.
- Credentials live only in `%LOCALAPPDATA%\oregon_sync\.env.config` on the client machine; never in the repo or the bundle.
- Nothing is deployed, installed or delivered to athena without an explicit operator action.

## Before the first production run

Decisions still open are listed at the top of the runbook. The one with a deadline: populate `Appointment Record Number 1`
with the PM appointment id in the ETL **before the migration load**, otherwise appointment changes never reach athena
through deltas.
