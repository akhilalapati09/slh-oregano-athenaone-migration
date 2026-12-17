# SLH data migration - per-client source database boxes (AWS)

These boxes stage a client's source-system database (for example an athenaPractice PM `.bak`) in SQL Server, so
the migration extracts for the target system (for example athenaOne) can be run against it.
**Files reach the boxes only through S3.** Oregano is the first client.

## Naming convention
`slh-migration-<client>-<source>-to-<target>[-<component>]`. For Oregano that is
`slh-migration-oregano-athenapm-to-athenaone`.

| | Shared (created once) | Per client (one stack each) |
|---|---|---|
| CloudFormation stack | `slh-migration-shared-s3` | `slh-migration-oregano-athenapm-to-athenaone` |
| S3 | `slh-migration-files-<account>-<region>`, laid out as `<client>/incoming/...` | (its own folder only) |
| Deployer CLI profile / identity | `slh-migration-deployer` (policy: `deployer-policy.json`) | |
| EC2 instance | | `…-ec2-instance` (r6i.large, Ubuntu 22.04, private subnet, IMDSv2) |
| EBS | | `…-ebs-root` 40 GB, `…-ebs-sqlserver-data` 500 GB at `/data`, `…-ebs-backup-staging` 200 GB at `/restore` |
| Network interface | | `…-eni` |
| Security group | | `…-sg-sqlserver-1433-from-vpn` (1433 from 10.0.0.0/16 mumbai-vpn only, no SSH) |
| IAM role | | `…-ec2-instance-role`: SSM core + **read `s3://<bucket>/<client>/*` only** + its own secret |
| IAM inline policy | | `…-s3-client-folder-read-policy` |
| Instance profile | | `…-ec2-instance-profile` |
| Launch template | | `…-launch-template` |
| Secret | | `slh-migration-oregano-athenapm-to-athenaone/source-sqlserver-sa-password` |

The IAM role, secret and security group are created **per client**, so one client's box can never read another
client's files or reuse its credentials. Only the bucket, the deployer identity and the scripts are shared.

The name lengths are capped (client 10, source 8, target 9 characters) so the IAM role name stays within AWS's
64-character limit.

## Tags (on every resource)
| Key | Value |
|---|---|
| `Name` | as in the table above |
| `Project` | `slh-oregano-athenapm-to-athenaone-migration` |
| `Workload` | `data-migration` (constant; the deployer's permissions and the all-client `leftovers` check key on it) |
| `Client` | `Oregano` |
| `SourceSystem` | `athenapm` |
| `TargetSystem` | `athenaone` |
| `Application` | `athenaPractice-PM-SQLServer-2022` |
| `Purpose` | `Stage <Client> <source> source DB from S3 for <target> migration` |
| `Environment` | `migration` |
| `Owner` | you provide |
| `ExpiresOn` | you provide |
| `DataClassification` | `PHI` |
| `ManagedBy` | `CloudFormation` |

## What a client box does on first boot
1. Formats `/data` and `/restore`.
2. Installs AWS CLI v2, SQL Server 2022 Developer and sqlcmd. The `sa` password comes from Secrets Manager.
3. Runs `/opt/slh-migration/restore-pm.sh` in the background as the systemd unit `slh-migration-restore`. The script:
   1. Downloads `s3://<bucket>/<client>/<BackupObject>` to `/restore`.
   2. Checks the SHA-256, if one was given.
   3. Picks the newest full backup set and checks the source version is 2022 or older.
   4. Builds `MOVE` clauses onto `/data` and checks free space. It stops if the backup uses FILESTREAM.
   5. Restores the database, sets it `READ_ONLY`, and deletes the local `.bak`.

   It is idempotent: if the database already exists, it does nothing.

The logs are `/var/log/slh-migration-{bootstrap,restore}.log`. They contain sizes and file names, no PHI.

## Runbook
```powershell
cd C:\Users\lovin\Akhil\Jobs\Oregano\aws
.\deploy.ps1 -Action create-bucket -Owner "<team>"                                    # once per account
.\deploy.ps1 -Action upload -Client oregano -LocalFile <path>\PM.bak                  # or the client uploads to oregano/incoming/
.\deploy.ps1 -Action deploy -Client oregano -ClientName Oregano -Owner "<team>" -ExpiresOn 2027-01-31 `
             -BackupObject incoming/PM.bak -BackupSha256 <hash>
.\deploy.ps1 -Action status -Client oregano        # until "RESTORE COMPLETE"
.\deploy.ps1 -Action password -Client oregano      # SSMS over the VPN: <SqlEndpoint>, user sa, Trust server certificate
.\deploy.ps1 -Action tune-down -Client oregano     # after the restore: deletes /restore, lowers IOPS
.\deploy.ps1 -Action stop -Client oregano          # overnight
.\deploy.ps1 -Action teardown -Client oregano      # at the end; then: -Action leftovers -Client oregano
```
A second client is the same commands with `-Client <code> -ClientName <Name>`. Add
`-SourceSystem` and `-TargetSystem` if they differ from athenapm and athenaone.

## Cost per client (us-east-1, on-demand, approximate)
| | Restore week, 24x7 | Month, working hours only |
|---|---|---|
| Per client box | ~$45 | ~$75 |

The shared bucket costs about $0.023 per GB-month. Files expire after 90 days.

## Known risks and assumptions
- The private subnet needs outbound internet through a NAT gateway. This is assumed because the old `sql-restore-ec2`
  ran there.
- The `RESTORE HEADERONLY` column positions follow Microsoft's documented order but are untested against this backup.
  If parsing fails, the restore stops with a clear error.
- A TDE-encrypted backup needs the certificate.
- A secret name stays reserved while it is pending deletion. Recreating the same client stack within that window fails.
- The `sa` login is used for now. A follow-up is a read-only login for running the extracts.

## Sync stack (Oregon migration sync: queues, state table, controller)
Stack `slh-migration-<client>-sync` (template `sync-stack.yaml`, tests `tests/test_sync_stack.py`). The agent on the client
machine talks to AWS only through two SQS queues and S3 writes; the controller (ECS Fargate) owns the work and keeps state in
DynamoDB. Everything holds PHI: all resources are tagged `DataClassification=PHI`, `Workload=data-migration`,
`Application=oregon-migration-sync`, plus `Owner` / `ExpiresOn`.

**Created by the stack** (names `slh-migration-oregano-sync-<component>`):

| Component | Resource |
|---|---|
| `commands`, `results` | SQS queues: SSE, TLS-only policy, visibility 900 s, 4 days retention, DLQ (14 days) after 5 receives |
| `state` | DynamoDB on-demand, keys `pk` / `sk`, PITR, SSE, deletion protection; **retained** when the stack is deleted |
| `agent-policy` | Agent: take `commands`, send `results`, write `oregano/sync/*`, read `oregano/query-packs/*` |
| `task-role`, `execution-role` | Controller (queues, table, S3 prefixes, box via SSM; no secret); Fargate pull/log |
| `controller` | ECR repo (scan on push, keep 10), log group `/slh-migration/oregano-sync/controller` (90 d), task + service |

The task is 1 vCPU / 2 GB, read-only root filesystem, non-root. The service runs at most one task: a deployment stops the old
controller before starting the new one (`MaximumPercent 100`, `MinimumHealthyPercent 0`, circuit breaker with rollback).

**Not created**: the agent's IAM user and access key (an admin does that by hand), the controller image, and a running
service (`DesiredCount: 0`). Three task-role actions cannot be resource-scoped and use `*` (commented in the template):
`ssm:GetCommandInvocation`, `ssm:DescribeInstanceInformation`, `ec2:DescribeInstances`. The execution role also uses `*`
for `ecr:GetAuthorizationToken`.

**Permissions boundary.** Both roles carry the boundary `slh-migration-sync-boundary` (`sync-boundary-policy.json`). It
is account-wide for `slh-migration-*` resources (every client's sync prefixes, any `Workload=data-migration` instance;
no secret), so it guards against escalation to admin; it is not a per-client fence. The deployer may
create or change `slh-migration-*-sync-*` roles only with that boundary (an explicit Deny covers every other way to
grant them rights, including names that also match the older EC2 role pattern), cannot remove it, and has no rights on
the boundary policy itself.
Changing `PermissionsBoundaryArn` on a stack update is blocked by that Deny on purpose and needs the AWS admin.

### Admin steps (AWS administrator, once)
1. Create the boundary managed policy `slh-migration-sync-boundary` from `aws/sync-boundary-policy.json`
   (`aws iam create-policy --policy-name slh-migration-sync-boundary --policy-document file://sync-boundary-policy.json`).
   Do this BEFORE applying the deployer additions. The deployer is not allowed to create or edit it.
2. Apply the new `Sync*` statements of `deployer-policy.json` to the policy of `slh-migration-deployer`.
3. After the stack is deployed, read `AgentPolicyArn` from its outputs (`-Action sync-status`).
4. Create IAM user `slh-migration-oregano-sync-agent` (no console access), attach `AgentPolicyArn` and nothing else. Also set
   a permissions boundary on that user, from `aws/sync-agent-boundary-policy.json` (create it first as managed policy
   `slh-migration-sync-agent-boundary`; it allows only the agent's queue actions on `slh-migration-*` queues, writes
   to the bucket's `*/sync/*` prefix and reads of `*/query-packs/*`). The deployer can create new versions of the agent
   policy, so the boundary caps what the agent user could ever be given.
5. Create one access key for that user and hand it to the operator for the agent's `.env.config`. Never commit it, paste it
   in chat or e-mail it.

### Deploy / status / teardown
```powershell
aws cloudformation validate-template --template-body file://sync-stack.yaml --profile slh-migration-deployer --region us-east-1
.\deploy.ps1 -Action deploy-sync -Client oregano -Owner "<team>" -ExpiresOn 2027-01-31 `
             -ClusterArn <ecs cluster arn> -SubnetIds subnet-aaa,subnet-bbb -SecurityGroupId sg-xxx
.\deploy.ps1 -Action sync-status -Client oregano        # outputs, queue depths, service desired/running
.\deploy.ps1 -Action teardown-sync -Client oregano      # lists queue contents and images, asks to type the stack name
```
`deploy-sync` only deploys the stack. On create it reads the box instance id from the box stack
(`slh-migration-oregano-athenapm-to-athenaone`) unless `-BoxInstanceId` is given; later runs keep previous parameter values.
The controller task gets no Secrets Manager access (the box reads its own sa password) and no port 1433 reach: it talks to
the box only through SSM, so its security group needs outbound HTTPS only. It never pushes an image or starts the service.
`validate-template` is read-only and was not run when the template was written: run it before the first deploy.

`teardown-sync` deletes the queues (unprocessed messages are lost) and the ECR repository with its images. It refuses to run
while `AgentPolicyArn` is still attached to the agent IAM user (the stack delete would fail at `iam:DeletePolicy` after the
queues and images were already gone): an AWS admin must first detach the policy from `slh-migration-oregano-sync-agent`
(and delete the user and its access key when the migration is over).

The state table stays after a teardown (deletion protection and `DeletionPolicy: Retain`), so a fresh `deploy-sync` fails
with "already exists". Either bring the table back into the new stack with a CloudFormation resource import (keeps the
data), or have an admin delete the table (turn off deletion protection first) once the state is confirmed unneeded.

### Deployer policy additions (`Sync*` statements)
Scoped to `slh-migration-*` names: SQS queues, DynamoDB tables, ECR repositories, log groups `/slh-migration/*`, ECS services
and task definitions. IAM managed policies are limited to `policy/slh-migration-*-sync-*` (this cannot match the boundary,
named `slh-migration-sync-boundary`), IAM roles to `role/slh-migration-*-sync-*` (create, put/delete/attach/detach policy
only with `iam:PermissionsBoundary` = the boundary ARN; an explicit Deny on changing or removing it), and `iam:PassRole` to
those roles with `iam:PassedToService = ecs-tasks.amazonaws.com`. ECS actions that support it
(`CreateService|UpdateService|DeleteService|DescribeServices|RunTask|DescribeTasks`) carry an `ecs:cluster` condition
(any cluster in the account; tighten to the controller's cluster ARN if wanted). `RegisterTaskDefinition`,
`DeregisterTaskDefinition` and `DescribeTaskDefinition` do not support resource-level permissions, so they use `*`, as does
`logs:DescribeLogGroups` (a list call, own statement `SyncLogGroupsDescribe`). `kms:CreateGrant|DescribeKey` is allowed on
`*` only via `dynamodb.us-east-1.amazonaws.com` (the table uses the AWS-managed key).

### Known limitation (pre-existing)
The older EC2 statements of the deployer policy (`IamRoleAndProfileByNamePattern` with `iam:PassRole` to EC2,
`ec2:RunInstances`, `ssm:SendCommand`) were not changed by this work and remain a path by which the deployer identity could
obtain broader rights. Giving them the same boundary treatment is a follow-up for the account admin.

### Operating the controller (commands never run - check them before the first use)
The deployer profile may read the controller's logs, push its image and run one-off controller commands
(`deployer-policy.json`: `SyncLogRead`, `SyncEcrLogin`, `SyncEcrPushImage`, `SyncEcsRunTaskInClusters`).

```
# controller sub-commands (status, start-run, etl-done, sync-now, approve-load, ...) run as one-off tasks of the
# service's task definition with a command override; prints the task ARN and the log command, waits (bounded,
# ~10 min) for the task to stop and prints its exit code (non-zero throws). `run` is refused (the service runs the
# loop); approve-load / reject-load / fail-run ask to type the stack name first, as teardown-sync does
.\deploy.ps1 -Action sync-run -Client oregano -Command "status"
.\deploy.ps1 -Action sync-run -Client oregano -Command 'approve-load L001 --by "Ops Reviewer"'
# read the service's log (and a one-off task's: --log-stream-names controller/controller/<task id>)
aws logs tail /slh-migration/oregano-sync/controller --since 1h --follow --profile slh-migration-deployer
# build and push the controller image (repository: output EcrRepositoryUri of -Action sync-status)
aws ecr get-login-password --profile slh-migration-deployer |
  docker login --username AWS --password-stdin <account>.dkr.ecr.us-east-1.amazonaws.com
docker build -f oregon_sync/controller/Dockerfile -t <EcrRepositoryUri>:<tag> .
docker push <EcrRepositoryUri>:<tag>
```
