<#
.SYNOPSIS
  Per-client migration source box: SQL Server on Ubuntu, fed ONLY from s3://<shared bucket>/<client>/.
  Names follow  slh-migration-<client>-<source>-to-<target>[-component].

.EXAMPLE
  # once per account
  .\deploy.ps1 -Action create-bucket -Owner "<team>"
  # per client
  .\deploy.ps1 -Action upload    -Client oregano -LocalFile D:\PM.bak                   # -> <bucket>/oregano/incoming/PM.bak
  .\deploy.ps1 -Action list-files -Client oregano
  .\deploy.ps1 -Action deploy    -Client oregano -ClientName Oregano -Owner "<team>" -ExpiresOn 2027-01-31 `
                                 -BackupObject incoming/PM.bak [-BackupSha256 <hash>]
  .\deploy.ps1 -Action status    -Client oregano
  .\deploy.ps1 -Action restore   -Client oregano -BackupObject incoming/PM.bak          # if not auto-started
  .\deploy.ps1 -Action password  -Client oregano                                        # sa password -> clipboard
  .\deploy.ps1 -Action shell     -Client oregano                                        # needs Session Manager plugin
  .\deploy.ps1 -Action tune-down -Client oregano                                        # after restore
  .\deploy.ps1 -Action stop|start -Client oregano
  .\deploy.ps1 -Action teardown  -Client oregano
  .\deploy.ps1 -Action leftovers [-Client oregano]                                      # all clients when omitted

  # sync stack (queues, state table, agent policy, ECS controller; stack slh-migration-<client>-sync)
  .\deploy.ps1 -Action deploy-sync   -Client oregano -Owner "<team>" -ExpiresOn 2027-01-31 `
                                     -ClusterArn <ecs cluster arn> -SubnetIds subnet-a,subnet-b -SecurityGroupId sg-x
  .\deploy.ps1 -Action sync-status   -Client oregano
  .\deploy.ps1 -Action sync-run      -Client oregano -Command "status"                  # a controller sub-command as a
  .\deploy.ps1 -Action sync-run      -Client oregano -Command 'approve-load L001 --by "Ops Reviewer"'   # one-off task
  .\deploy.ps1 -Action teardown-sync -Client oregano                                    # confirms first

.NOTES
  Uses the shared CLI profile slh-migration-deployer (permissions: deployer-policy.json).
  deploy = create-or-update and is safe to re-run; parameters not passed keep their previous values.
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory)]
  [ValidateSet('create-bucket', 'upload', 'list-files', 'deploy', 'status', 'restore', 'shell', 'tunnel', 'password',
               'tune-down', 'stop', 'start', 'leftovers', 'teardown', 'deploy-sync', 'sync-status', 'sync-run',
               'teardown-sync')]
  [string]$Action,
  [ValidatePattern('^[a-z0-9]{2,10}$')] [string]$Client,
  [string]$ClientName,
  [ValidatePattern('^[a-z0-9]{2,8}$')] [string]$SourceSystem = 'athenapm',
  [ValidatePattern('^[a-z0-9]{2,9}$')] [string]$TargetSystem = 'athenaone',
  [string]$Region = 'us-east-1',
  [string]$AwsProfile = 'slh-migration-deployer',
  [string]$VpcId = 'vpc-db6e9cbf',            # SLH-All-vpc
  [string]$SubnetId = 'subnet-66abe94d',      # SLH-Prod-1b-private
  [string]$VpnCidr = '10.0.0.0/16',           # mumbai-vpn
  [string]$InstanceType = 'r6i.large',
  [int]$DataVolumeGb = 500,
  [ValidatePattern('^[A-Za-z0-9!_.*()/-]*$')] [string]$BackupObject,
  [string]$BackupSha256,
  [string]$DatabaseName,
  [string]$LocalFile,
  [string]$Owner,
  [ValidatePattern('^\d{4}-\d{2}-\d{2}$')] [string]$ExpiresOn,
  [switch]$AllowReplacement,
  [ValidatePattern('^(arn:aws:ecs:[a-z0-9-]+:\d{12}:cluster/[A-Za-z0-9_-]+)?$')] [string]$ClusterArn,   # deploy-sync
  [ValidatePattern('^(subnet-[0-9a-f]{8,17})?$')] [string[]]$SubnetIds,                                  # deploy-sync
  [ValidatePattern('^(sg-[0-9a-f]{8,17})?$')] [string]$SecurityGroupId,                                  # deploy-sync
  [ValidatePattern('^(i-[0-9a-f]{8,17})?$')] [string]$BoxInstanceId,          # deploy-sync; default: migration box stack
  [ValidatePattern('^[A-Za-z0-9 ._@"=-]*$')] [string]$Command,                 # sync-run: controller sub-command and args
  [ValidatePattern('^([A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?$')] [string]$ImageTag,                         # deploy-sync
  [ValidateRange(1, 168)] [int]$SyncIntervalHours,   # deploy-sync: delta cycle interval (template default 24)
  [ValidateSet('', 'slh-rpa-intg', 'slh-rpa')] [string]$Bucket,   # deploy-sync: data bucket (testing / production)
  [ValidatePattern('^([A-Za-z][A-Za-z0-9_.-]{0,63}(/[A-Za-z][A-Za-z0-9_.-]{0,63}){0,3})?$')] [string]$S3Folder,   # deploy-sync, deploy
  [ValidateRange(1024, 65535)] [int]$LocalPort = 14333   # tunnel: localhost port for IntelliJ / DBeaver / SSMS
)

$ErrorActionPreference = 'Stop'
$SharedStack = 'slh-migration-shared-s3'
$common = @('--region', $Region)
if ($AwsProfile) { $common += @('--profile', $AwsProfile) }

function Assert-SessionPlugin {
  $default = 'C:\Program Files\Amazon\SessionManagerPlugin\bin'
  if (-not (Get-Command session-manager-plugin -ErrorAction SilentlyContinue) -and (Test-Path "$default\session-manager-plugin.exe")) {
    $env:Path += ";$default"          # installed, but this window started before the installer updated PATH
  }
  if (-not (Get-Command session-manager-plugin -ErrorAction SilentlyContinue)) {
    throw ('Install the Session Manager plugin first: https://docs.aws.amazon.com/systems-manager/latest/userguide/' +
           'session-manager-working-with-install-plugin.html')
  }
}

function Invoke-Aws {
  $out = & aws @args @common --output json
  if ($LASTEXITCODE -ne 0) { throw "aws $($args[0]) $($args[1]) failed (exit $LASTEXITCODE)" }
  if ($out) { return ($out -join "`n") | ConvertFrom-Json }
}

function Get-StackOutputs([string]$name) {
  $s = (Invoke-Aws cloudformation describe-stacks --stack-name $name).Stacks[0]
  $o = [ordered]@{ Stack = $name; Status = $s.StackStatus }
  foreach ($kv in $s.Outputs) { $o[$kv.OutputKey] = $kv.OutputValue }
  return $o
}

function Test-StackExists([string]$name) {
  try { $null = Get-StackOutputs $name; return $true } catch { return $false }
}

function Invoke-Deploy([string]$name, [string]$file, [hashtable]$overrides, [string[]]$stackTags) {
  $cmd = @('cloudformation', 'deploy', '--template-file', (Join-Path $PSScriptRoot $file), '--stack-name', $name,
           '--capabilities', 'CAPABILITY_NAMED_IAM', '--no-fail-on-empty-changeset')
  $params = @($overrides.GetEnumerator() | Where-Object { "$($_.Value)" -ne '' } | ForEach-Object { "$($_.Key)=$($_.Value)" })
  if ($params) { $cmd += @('--parameter-overrides') + $params }
  if ($stackTags) { $cmd += @('--tags') + $stackTags }
  if (-not (Test-StackExists $name)) {
    & aws @cmd @common
    if ($LASTEXITCODE -ne 0) { throw "cloudformation deploy of $name failed (exit $LASTEXITCODE) - check stack events" }
    return
  }
  # Existing stack: preview first. A replaced instance/volume would destroy the restored database, so block it
  # unless -AllowReplacement is passed explicitly.
  $out = (& aws @cmd --no-execute-changeset @common) -join "`n"
  if ($LASTEXITCODE -ne 0) { throw "change set for $name failed (exit $LASTEXITCODE)" }
  $arn = [regex]::Match($out, 'arn:aws:cloudformation:\S+:changeSet/\S+').Value
  if (-not $arn) { Write-Host "No changes for $name."; return }
  $cs = Invoke-Aws cloudformation describe-change-set --change-set-name $arn
  $cs.Changes.ResourceChange |
    ForEach-Object { "{0,-8} {1,-26} replacement={2}" -f $_.Action, $_.LogicalResourceId, $_.Replacement }
  $risky = @($cs.Changes.ResourceChange | Where-Object { $_.Replacement -in 'True', 'Conditional' -or $_.Action -eq 'Remove' } |
             Where-Object { $_.ResourceType -in 'AWS::EC2::Instance', 'AWS::EC2::Volume' } |
             Where-Object { $_.LogicalResourceId -ne 'StagingVolume' })
  if ($risky -and -not $AllowReplacement) {
    Invoke-Aws cloudformation delete-change-set --change-set-name $arn | Out-Null
    throw "BLOCKED: change would replace/remove $($risky.LogicalResourceId -join ', ') (restored DB lost). " +
          'Re-run with -AllowReplacement only if that is intended.'
  }
  Invoke-Aws cloudformation execute-change-set --change-set-name $arn | Out-Null
  & aws cloudformation wait stack-update-complete --stack-name $name @common
  if ($LASTEXITCODE -ne 0) { throw "update of $name did not complete - check stack events" }
}

# Parameter-only update on the template already deployed (never picks up local template edits).
function Update-StackParams([string]$name, [hashtable]$changes) {
  $current = (Invoke-Aws cloudformation describe-stacks --stack-name $name).Stacks[0].Parameters
  $params = @($current | ForEach-Object {
    if ($changes.ContainsKey($_.ParameterKey)) {
      @{ ParameterKey = $_.ParameterKey; ParameterValue = "$($changes[$_.ParameterKey])" }
    }
    else { @{ ParameterKey = $_.ParameterKey; UsePreviousValue = $true } } })
  $pf = New-TemporaryFile
  try {
    Set-Content -Path $pf -Value (ConvertTo-Json -InputObject $params -Compress) -Encoding ascii
    Invoke-Aws cloudformation update-stack --stack-name $name --use-previous-template --parameters "file://$pf" `
      --capabilities CAPABILITY_NAMED_IAM | Out-Null
  } finally { Remove-Item $pf -Force }
  & aws cloudformation wait stack-update-complete --stack-name $name @common
  if ($LASTEXITCODE -ne 0) { throw "update of $name did not complete - check stack events" }
}

function Invoke-OnBox([string]$instanceId, [string]$script, [int]$waitSec = 60) {
  $paramFile = New-TemporaryFile
  try {
    Set-Content -Path $paramFile -Value (@{ commands = @($script) } | ConvertTo-Json -Compress) -Encoding ascii
    $cmd = Invoke-Aws ssm send-command --instance-ids $instanceId --document-name AWS-RunShellScript `
      --parameters "file://$paramFile" --timeout-seconds 120 --comment "$Stack $Action"
  } finally { Remove-Item $paramFile -Force }
  $deadline = (Get-Date).AddSeconds($waitSec)
  do {
    Start-Sleep -Seconds 3
    $r = Invoke-Aws ssm get-command-invocation --command-id $cmd.Command.CommandId --instance-id $instanceId
  } while ($r.Status -in 'Pending', 'InProgress', 'Delayed' -and (Get-Date) -lt $deadline)
  if ($r.StandardErrorContent) { Write-Warning $r.StandardErrorContent }
  return $r.StandardOutputContent
}

function Get-SharedBucket { (Get-StackOutputs $SharedStack).BucketName }

# Read-only: approximate message counts of one sync queue, or a note if the queue does not exist.
function Get-QueueDepth([string]$queueName) {
  $ErrorActionPreference = 'Continue'      # function scope: read the CLI's stderr instead of stopping on it
  $text = (& aws sqs get-queue-url --queue-name $queueName @common --output json 2>&1 | Out-String)
  if ($LASTEXITCODE -ne 0) {
    # Only "queue does not exist" is a normal answer; AccessDenied, throttling etc. must stop the caller.
    if ($text -match 'NonExistentQueue|does not exist') { return "{0,-45} (not found)" -f $queueName }
    throw "get-queue-url $queueName failed: $text"
  }
  $url = ($text | ConvertFrom-Json).QueueUrl
  $a = (Invoke-Aws sqs get-queue-attributes --queue-url $url --attribute-names ApproximateNumberOfMessages `
          ApproximateNumberOfMessagesNotVisible).Attributes
  return "{0,-45} waiting={1} in-flight={2}" -f $queueName, $a.ApproximateNumberOfMessages,
         $a.ApproximateNumberOfMessagesNotVisible
}

function Get-SyncQueueNames {
  'commands', 'commands-dlq', 'results', 'results-dlq' | ForEach-Object { "slh-migration-$Client-sync-$_" }
}

$clientActions = 'upload', 'list-files', 'deploy', 'status', 'restore', 'shell', 'password', 'tune-down', 'stop', 'start',
                 'teardown', 'deploy-sync', 'sync-status', 'sync-run', 'teardown-sync'
if ($Action -in $clientActions -and -not $Client) { throw "-Client <code> is required for -Action $Action" }
$Stack = "slh-migration-$Client-$SourceSystem-to-$TargetSystem"
$Project = "slh-$Client-$SourceSystem-to-$TargetSystem-migration"
$SyncStack = "slh-migration-$Client-sync"

switch ($Action) {
  'create-bucket' {
    if (-not $Owner) { throw '-Owner is required' }
    Invoke-Deploy $SharedStack 'shared-s3-stack.yaml' @{ OwnerTag = $Owner } @(
      'Project=slh-migration-shared', 'Workload=data-migration', "Owner=$Owner", 'DataClassification=PHI',
      'ManagedBy=CloudFormation')
    Get-StackOutputs $SharedStack | Format-Table -AutoSize
  }

  'upload' {
    if (-not $LocalFile -or -not (Test-Path $LocalFile)) { throw '-LocalFile <path> is required' }
    $dest = "s3://$(Get-SharedBucket)/$Client/incoming/$(Split-Path $LocalFile -Leaf)"
    Write-Host "Uploading to $dest (multipart, resumable by re-running)"
    & aws s3 cp $LocalFile $dest @common
    if ($LASTEXITCODE -ne 0) { throw 'upload failed' }
    $hash = (Get-FileHash -Algorithm SHA256 -Path $LocalFile).Hash.ToLower()
    Write-Host "SHA-256 $hash  - compare with the client's value, then pass it as -BackupSha256 on deploy"
  }

  'list-files' {
    & aws s3 ls "s3://$(Get-SharedBucket)/$Client/" --recursive --human-readable @common
  }

  'deploy' {
    if (-not (Test-StackExists $Stack)) {
      foreach ($p in 'ClientName', 'Owner', 'ExpiresOn') {
        if (-not (Get-Variable $p -ValueOnly)) { throw "-$p is required when creating $Stack" }
      }
      if (-not $DatabaseName) { $DatabaseName = "${SourceSystem}_$Client" }
    }
    $tags = @()
    if ($Owner -and $ExpiresOn -and $ClientName) {
      $tags = @("Project=$Project", 'Workload=data-migration', "Client=$ClientName", "SourceSystem=$SourceSystem",
                "TargetSystem=$TargetSystem", 'Environment=migration', "Owner=$Owner", "ExpiresOn=$ExpiresOn",
                'DataClassification=PHI', 'ManagedBy=CloudFormation')
    }
    Invoke-Deploy $Stack 'client-migration-source-db-stack.yaml' @{
      ClientCode = $Client; ClientName = $ClientName; SourceSystem = $SourceSystem; TargetSystem = $TargetSystem
      VpcId = $VpcId; SubnetId = $SubnetId; VpnCidr = $VpnCidr; InstanceType = $InstanceType; DataVolumeGb = $DataVolumeGb
      BackupObject = $BackupObject; BackupSha256 = $BackupSha256; DatabaseName = $DatabaseName
      DataFolder = $S3Folder                          # box access to <folder> in the data buckets; unset: keep the previous value
      OwnerTag = $Owner; ExpiresOnTag = $ExpiresOn } $tags
    Get-StackOutputs $Stack | Format-Table -AutoSize
    Write-Host "SQL Server install ~10 min, then the restore runs in the background. Watch: -Action status -Client $Client"
  }

  'status' {
    $o = Get-StackOutputs $Stack
    $o | Format-Table -AutoSize
    $script = 'cd /var/lib/slh-migration 2>/dev/null && echo "markers: $(ls -1 | tr ''\n'' '' '')"; ' +
              'df -h /data /restore 2>/dev/null; echo "--- bootstrap"; tail -n 12 /var/log/slh-migration-bootstrap.log; ' +
              'echo "--- restore"; tail -n 12 /var/log/slh-migration-restore.log 2>/dev/null || echo "(not started)"'
    Invoke-OnBox $o.InstanceId $script
  }

  'restore' {
    if (-not $BackupObject) { throw '-BackupObject <path inside the client folder> is required, e.g. incoming/PM.bak' }
    $o = Get-StackOutputs $Stack
    $db = if ($DatabaseName) { $DatabaseName } else { "${SourceSystem}_$Client" }
    if ($db -notmatch '^[A-Za-z0-9_]{1,64}$') { throw 'DatabaseName: letters, digits, underscore only' }
    $uri = "s3://$(Get-SharedBucket)/$Client/$BackupObject"
    $script = "systemctl is-active --quiet slh-migration-restore && echo 'restore already running' || " +
              "systemd-run --unit=slh-migration-restore --collect /opt/slh-migration/restore-pm.sh '$uri' '$db'"
    Invoke-OnBox $o.InstanceId $script
    Write-Host "Started. Follow progress: .\deploy.ps1 -Action status -Client $Client"
  }

  'shell' {
    Assert-SessionPlugin
    & aws ssm start-session --target (Get-StackOutputs $Stack).InstanceId @common
  }

  'tunnel' {
    # Encrypted SSM port forward: localhost:$LocalPort -> box:1433. No public IP, no security-group change.
    # IAM only allows this from the approved VPN exit IPs. Leave this window open while you work; Ctrl+C closes it.
    Assert-SessionPlugin
    $o = Get-StackOutputs $Stack
    if ((Invoke-Aws ec2 describe-instances --instance-ids $o.InstanceId --query 'Reservations[0].Instances[0].State.Name') -ne 'running') {
      throw 'The box is not running - start it first: .\deploy.ps1 -Action start -Client ' + $Client
    }
    if (Get-NetTCPConnection -State Listen -LocalPort $LocalPort -ErrorAction SilentlyContinue) {
      throw "localhost:$LocalPort is already in use (a tunnel may already be open). Use -LocalPort to pick another."
    }
    Write-Host "Tunnel: localhost:$LocalPort -> $($o.InstanceId):1433   (Ctrl+C to close)"
    Write-Host "IntelliJ / DBeaver: SQL Server, host localhost, port $LocalPort, user sa, trust server certificate."
    Write-Host "Password: run '.\deploy.ps1 -Action password -Client $Client' in another window (copies it to the clipboard)."
    & aws ssm start-session --target $o.InstanceId --document-name AWS-StartPortForwardingSession `
      --parameters "portNumber=1433,localPortNumber=$LocalPort" @common
  }

  'password' {
    $o = Get-StackOutputs $Stack
    $s = Invoke-Aws secretsmanager get-secret-value --secret-id $o.SaPasswordSecretArn --query '{v:SecretString}'
    Set-Clipboard -Value $s.v
    Write-Host "sa password copied to clipboard (not printed). SSMS: $($o.SqlEndpoint), SQL auth, user sa,"
    Write-Host 'Trust server certificate = checked. Clear the clipboard after use.'
  }

  'tune-down' {
    Write-Warning ('This DELETES the /restore staging disk and everything on it, including the kept .bak copy. ' +
                   'Run only after RESTORE COMPLETE and once the S3 backup copy exists.')
    if ((Read-Host "Type DELETE-STAGING to continue") -ne 'DELETE-STAGING') { throw 'Cancelled - nothing changed' }
    Update-StackParams $Stack @{ CreateStagingVolume = 'false'; DataVolumeIops = 3000; DataVolumeThroughput = 125 }
    Get-StackOutputs $Stack | Format-Table -AutoSize
  }

  'stop'  { Invoke-Aws ec2 stop-instances  --instance-ids (Get-StackOutputs $Stack).InstanceId | Out-Null; 'stopping' }
  'start' { Invoke-Aws ec2 start-instances --instance-ids (Get-StackOutputs $Stack).InstanceId | Out-Null; 'starting' }

  'leftovers' {
    $filter = if ($Client) { "Key=Project,Values=$Project" } else { 'Key=Workload,Values=data-migration' }
    $r = Invoke-Aws resourcegroupstaggingapi get-resources --tag-filters $filter
    if (-not $r.ResourceTagMappingList) { "Nothing tagged $filter remains." }
    else { $r.ResourceTagMappingList | ForEach-Object { $_.ResourceARN } }
  }

  'deploy-sync' {
    if (-not (Test-StackExists $SyncStack)) {
      foreach ($p in 'Owner', 'ExpiresOn', 'ClusterArn', 'SubnetIds', 'SecurityGroupId') {
        if (-not (Get-Variable $p -ValueOnly)) { throw "-$p is required when creating $SyncStack" }
      }
      if (-not $BoxInstanceId) { $BoxInstanceId = (Get-StackOutputs $Stack).InstanceId }   # default: the migration box stack
    }
    $tags = @()
    if ($Owner -and $ExpiresOn) {
      $tags = @("Project=slh-$Client-migration-sync", 'Workload=data-migration', "Client=$Client",
                'Application=oregon-migration-sync', 'Environment=migration', "Owner=$Owner", "ExpiresOn=$ExpiresOn",
                'DataClassification=PHI', 'ManagedBy=CloudFormation')
    }
    # Only the stack: no image push, no service start (DesiredCount stays 0 until it is started on purpose).
    Invoke-Deploy $SyncStack 'sync-stack.yaml' @{
      Client = $Client; ClusterArn = $ClusterArn; SubnetIds = ($SubnetIds -join ','); SecurityGroupId = $SecurityGroupId
      BoxInstanceId = $BoxInstanceId; ImageTag = $ImageTag
      SyncIntervalHours = $(if ($SyncIntervalHours) { $SyncIntervalHours } else { '' })   # unset: keep the previous value
      Bucket = $Bucket; S3Folder = $S3Folder          # unset: keep the previous value (template default on create)
      Owner = $Owner; ExpiresOn = $ExpiresOn } $tags
    Get-StackOutputs $SyncStack | Format-Table -AutoSize
    Write-Host 'Next: an AWS admin creates the agent IAM user and attaches AgentPolicyArn (README, Sync stack).'
  }

  'sync-status' {
    $o = Get-StackOutputs $SyncStack
    $o | Format-Table -AutoSize
    Get-SyncQueueNames | ForEach-Object { Get-QueueDepth $_ }
    $cluster = ((Invoke-Aws cloudformation describe-stacks --stack-name $SyncStack).Stacks[0].Parameters |
                Where-Object ParameterKey -eq 'ClusterArn').ParameterValue
    $svc = (Invoke-Aws ecs describe-services --cluster $cluster --services $o.ServiceName).services[0]
    "service {0}: desired={1} running={2} pending={3}" -f $svc.serviceName, $svc.desiredCount, $svc.runningCount,
      $svc.pendingCount
  }

  'sync-run' {
    # A controller sub-command (status, etl-done, approve-load, ...) as a one-off task of the service's task definition,
    # in the service's network configuration, with a command override. Waits (bounded) for the task to stop, prints its
    # exit code and how to read its log.
    if (-not $Command) { throw '-Command "<sub-command and arguments>" is required, e.g. -Command "status"' }
    $tokens = @([regex]::Matches($Command, '"[^"]*"|\S+') | ForEach-Object { $_.Value.Trim('"') })
    if ($tokens[0] -eq 'run') { throw "Refused: 'run' would start a second controller loop beside the service" }
    if ($tokens[0] -in 'approve-load', 'reject-load', 'fail-run') {
      Write-Warning "$($tokens[0]) changes the state of the $Client sync: $Command"
      $answer = Read-Host "Type the stack name '$SyncStack' to confirm"
      if ($answer -ne $SyncStack) { throw 'Confirmation did not match - nothing run' }
    }
    $o = Get-StackOutputs $SyncStack
    $cluster = ((Invoke-Aws cloudformation describe-stacks --stack-name $SyncStack).Stacks[0].Parameters |
                Where-Object ParameterKey -eq 'ClusterArn').ParameterValue
    $svc = (Invoke-Aws ecs describe-services --cluster $cluster --services $o.ServiceName).services[0]
    $work = Join-Path ([IO.Path]::GetTempPath()) "sync-run-$([guid]::NewGuid())"
    New-Item -ItemType Directory -Path $work | Out-Null
    try {
      $net = Join-Path $work 'network.json'
      $over = Join-Path $work 'overrides.json'
      $svc.networkConfiguration | ConvertTo-Json -Depth 5 | Set-Content -Encoding ascii $net
      @{ containerOverrides = @(@{ name = 'controller'; command = $tokens }) } | ConvertTo-Json -Depth 5 |
        Set-Content -Encoding ascii $over
      $run = Invoke-Aws ecs run-task --cluster $cluster --task-definition $svc.taskDefinition --launch-type FARGATE `
               --network-configuration "file://$net" --overrides "file://$over"
    } finally {
      Remove-Item -Recurse -Force $work
    }
    if (@($run.failures).Count -gt 0) {
      throw "run-task failed: $(@($run.failures | ForEach-Object { "$($_.arn) $($_.reason)" }) -join '; ')"
    }
    $task = @($run.tasks)[0]
    if (-not $task) { throw 'run-task started no task' }
    $taskId = ($task.taskArn -split '/')[-1]
    "task $($task.taskArn)"
    "log (the sub-command's output; counts and codes only):"
    "  aws logs tail $($o.LogGroupName) --log-stream-names controller/controller/$taskId --follow " +
      "--profile $AwsProfile --region $Region"
    & aws ecs wait tasks-stopped --cluster $cluster --tasks $task.taskArn @common   # the waiter gives up after ~10 min
    if ($LASTEXITCODE -ne 0) { throw "task $taskId did not stop within the wait; check it with sync-status and the log" }
    $stopped = @((Invoke-Aws ecs describe-tasks --cluster $cluster --tasks $task.taskArn).tasks)[0]
    $exit = @($stopped.containers | Where-Object name -eq 'controller')[0].exitCode
    "exit code $exit ($($stopped.stoppedReason))"
    if ($exit -ne 0) { throw "controller $($tokens[0]) exited $exit - read the log above" }
  }

  'teardown-sync' {
    $o = Get-StackOutputs $SyncStack
    # An attached agent policy makes the stack delete fail at iam:DeletePolicy AFTER the queues and images are gone.
    $e = Invoke-Aws iam list-entities-for-policy --policy-arn $o.AgentPolicyArn
    $attached = @($e.PolicyUsers.UserName) + @($e.PolicyGroups.GroupName) + @($e.PolicyRoles.RoleName) | Where-Object { $_ }
    if ($attached) {
      throw "Nothing deleted: $($o.AgentPolicyArn) is still attached to $($attached -join ', '). " +
            'An AWS admin must detach the policy from the agent IAM user first.'
    }
    Write-Warning "Deletes $SyncStack : the queues below (unprocessed messages are LOST), the ECR repository and ALL its images,"
    Write-Warning 'the ECS service and task definition, the roles, the agent policy and the log group.'
    Get-SyncQueueNames | ForEach-Object { Get-QueueDepth $_ }
    $repo = ($o.EcrRepositoryUri -split '/', 2)[1]
    $images = @((Invoke-Aws ecr list-images --repository-name $repo).imageIds).Count
    Write-Warning "ECR repository $repo : $images image(s) will be deleted."
    Write-Warning "The state table $($o.StateTableName) is RETAINED (deletion protection, DeletionPolicy Retain): delete by hand."
    Write-Warning 'The agent IAM user and its access key are not part of this stack: an admin removes them.'
    $answer = Read-Host "Type the stack name '$SyncStack' to confirm"
    if ($answer -ne $SyncStack) { throw 'Confirmation did not match - nothing deleted' }
    Invoke-Aws cloudformation delete-stack --stack-name $SyncStack | Out-Null
    & aws cloudformation wait stack-delete-complete --stack-name $SyncStack @common
    if ($LASTEXITCODE -ne 0) { throw 'Stack delete did not complete - check stack events' }
    "Stack deleted. Retained: DynamoDB table $($o.StateTableName)."
  }

  'teardown' {
    $o = Get-StackOutputs $Stack
    Write-Warning "Deletes $Stack : instance $($o.InstanceId), its volumes (restored PHI database), SG, IAM role, secret."
    Write-Warning "Files in s3://<shared bucket>/$Client/ are NOT touched - remove them once the migration is signed off."
    $answer = Read-Host "Type the stack name '$Stack' to confirm"
    if ($answer -ne $Stack) { throw 'Confirmation did not match - nothing deleted' }
    Invoke-Aws cloudformation delete-stack --stack-name $Stack | Out-Null
    & aws cloudformation wait stack-delete-complete --stack-name $Stack @common
    if ($LASTEXITCODE -ne 0) { throw 'Stack delete did not complete - check stack events' }
    "Stack deleted. Confirm with: .\deploy.ps1 -Action leftovers -Client $Client"
  }
}
