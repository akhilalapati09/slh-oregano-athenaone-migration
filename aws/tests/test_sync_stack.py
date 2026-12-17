"""Structural tests for aws/sync-stack.yaml and the sync additions to aws/deployer-policy.json.

No AWS calls: the template is parsed locally (CloudFormation short tags become plain dicts) and asserted on.
"""
import fnmatch
import json
import re
from pathlib import Path

import pytest
import yaml

AWS_DIR = Path(__file__).resolve().parent.parent
TEMPLATE = AWS_DIR / "sync-stack.yaml"
DEPLOYER_POLICY = AWS_DIR / "deployer-policy.json"

ACCOUNT = "366218099789"
REGION = "us-east-1"

# Resource types that cannot carry tags in CloudFormation.
NON_TAGGABLE_TYPES = {"AWS::SQS::QueuePolicy", "AWS::IAM::ManagedPolicy"}
REQUIRED_TAGS = {"DataClassification": "PHI", "Workload": "data-migration", "Application": "oregon-migration-sync"}

AGENT_ACTIONS_COMMANDS = {"sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"}
AGENT_ACTIONS_RESULTS = {"sqs:SendMessage", "sqs:GetQueueAttributes"}
AGENT_ACTIONS_S3 = {"s3:PutObject", "s3:AbortMultipartUpload"}
AGENT_ACTIONS_PACKS = {"s3:GetObject"}   # signed query packs only - the agent reads them, we publish them


# ---------------------------------------------------------------- loading helpers
class _CfnLoader(yaml.SafeLoader):
    """SafeLoader that turns CloudFormation short-form tags into their long-form dicts."""


def _construct_tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    if suffix == "Ref":
        return {"Ref": value}
    if suffix == "Condition":
        return {"Condition": value}
    if suffix == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {f"Fn::{suffix}": value}


_CfnLoader.add_multi_constructor("!", _construct_tag)


def _render(node):
    """Readable string for a template value: Ref -> ${X}, GetAtt -> ${X.Attr}, Sub -> its text with variables rendered."""
    if isinstance(node, str):
        return node.replace("${AWS::Partition}", "aws")
    if isinstance(node, dict) and set(node) == {"Ref"}:
        return "${%s}" % node["Ref"]
    if isinstance(node, dict) and set(node) == {"Fn::GetAtt"}:
        return "${%s}" % ".".join(node["Fn::GetAtt"])
    if isinstance(node, dict) and set(node) == {"Fn::Sub"}:
        value = node["Fn::Sub"]
        if isinstance(value, str):
            return _render(value)
        text, variables = value
        for name, sub in variables.items():
            text = text.replace("${%s}" % name, _render(sub))
        return _render(text)
    return json.dumps(node, sort_keys=True)


@pytest.fixture(scope="module")
def template():
    return yaml.load(TEMPLATE.read_text(encoding="utf-8"), Loader=_CfnLoader)


@pytest.fixture(scope="module")
def resources(template):
    return template["Resources"]


@pytest.fixture(scope="module")
def deployer():
    return json.loads(DEPLOYER_POLICY.read_text(encoding="utf-8"))


def _of_type(resources, rtype):
    return {name: r for name, r in resources.items() if r["Type"] == rtype}


def _one(resources, rtype, name_suffix=None):
    found = _of_type(resources, rtype)
    if name_suffix:
        found = {n: r for n, r in found.items() if n.endswith(name_suffix)}
    assert len(found) == 1, f"expected one {rtype} {name_suffix or ''}, got {sorted(found)}"
    return next(iter(found.values()))


def _statements(policy_document):
    stmts = policy_document["Statement"]
    return stmts if isinstance(stmts, list) else [stmts]


def _actions(stmt):
    actions = stmt["Action"]
    return [actions] if isinstance(actions, str) else list(actions)


def _resources_of(stmt):
    res = stmt["Resource"]
    return [_render(res)] if not isinstance(res, list) else [_render(r) for r in res]


def _by_action(policy_document):
    """action -> list of (effect, rendered resources, condition) over all statements."""
    out = {}
    for stmt in _statements(policy_document):
        for action in _actions(stmt):
            out.setdefault(action, []).append((stmt["Effect"], _resources_of(stmt), stmt.get("Condition")))
    return out


def _tags(resource):
    return {t["Key"]: _render(t["Value"]) for t in resource["Properties"]["Tags"]}


def _task_role_policy(resources):
    role = _one(resources, "AWS::IAM::Role", "TaskRole")
    (policy,) = role["Properties"]["Policies"]
    return policy["PolicyDocument"]


def _execution_role_policy(resources):
    role = _one(resources, "AWS::IAM::Role", "ExecutionRole")
    (policy,) = role["Properties"]["Policies"]
    return policy["PolicyDocument"]


# ---------------------------------------------------------------- template: interface
def test_outputs_and_parameters_match_the_interface(template):
    assert {
        "CommandQueueUrl", "ResultQueueUrl", "StateTableName", "AgentPolicyArn", "EcrRepositoryUri", "TaskRoleArn",
        "ServiceName", "LogGroupName",
    } <= set(template["Outputs"])
    assert {
        "Client", "Bucket", "ClusterArn", "SubnetIds", "SecurityGroupId", "BoxInstanceId", "ImageTag",
        "Owner", "ExpiresOn",
    } <= set(template["Parameters"])
    assert "BoxSaSecretArn" not in template["Parameters"]          # the box fetches its own sa password
    assert "1433" not in template["Parameters"]["SecurityGroupId"]["Description"]   # the task reaches the box via SSM only
    assert template["Parameters"]["ImageTag"]["Default"] == "latest"


# ---------------------------------------------------------------- agent managed policy
def test_agent_policy_write_only_prefix_scoped(resources):
    policy = _one(resources, "AWS::IAM::ManagedPolicy")
    by_action = _by_action(policy["Properties"]["PolicyDocument"])
    commands = "${CommandsQueue.Arn}"
    results = "${ResultsQueue.Arn}"
    s3_sync = "arn:aws:s3:::${Bucket}/${S3Folder}/sync/*"
    s3_packs = "arn:aws:s3:::${Bucket}/${S3Folder}/query-packs/*"

    assert set(by_action) == AGENT_ACTIONS_COMMANDS | AGENT_ACTIONS_RESULTS | AGENT_ACTIONS_S3 | AGENT_ACTIONS_PACKS
    for action in AGENT_ACTIONS_COMMANDS | AGENT_ACTIONS_RESULTS:      # GetQueueAttributes is granted on both queues
        expected = [("Allow", [queue], None) for queue, actions in ((commands, AGENT_ACTIONS_COMMANDS),
                                                                    (results, AGENT_ACTIONS_RESULTS)) if action in actions]
        assert by_action[action] == expected
    for action in AGENT_ACTIONS_S3:
        assert by_action[action] == [("Allow", [s3_sync], None)]
    assert by_action["s3:GetObject"] == [("Allow", [s3_packs], None)]   # never sync/: the agent cannot read back uploads
    assert "s3:ListBucket" not in by_action
    assert "s3:DeleteObject" not in by_action


def test_no_iam_user_or_access_key_in_stack(resources):
    assert not {r["Type"] for r in resources.values()} & {"AWS::IAM::User", "AWS::IAM::AccessKey"}


# ---------------------------------------------------------------- queues
def test_queues_encrypted_with_dlq(resources):
    queues = _of_type(resources, "AWS::SQS::Queue")
    dlq_names = {n for n, q in queues.items() if "RedrivePolicy" not in q["Properties"]}
    live = {n: q for n, q in queues.items() if n not in dlq_names}
    assert len(live) == 2 and len(dlq_names) == 2
    for queue in queues.values():
        assert queue["Properties"]["SqsManagedSseEnabled"] is True
    for name, queue in live.items():
        props = queue["Properties"]
        assert props["VisibilityTimeout"] == 900
        assert props["MessageRetentionPeriod"] == 345600
        redrive = props["RedrivePolicy"]
        assert redrive["maxReceiveCount"] == 5
        target = redrive["deadLetterTargetArn"]["Fn::GetAtt"]
        assert target[0] in dlq_names and target[1] == "Arn"
    assert len({q["Properties"]["RedrivePolicy"]["deadLetterTargetArn"]["Fn::GetAtt"][0] for q in live.values()}) == 2
    for name in dlq_names:
        assert queues[name]["Properties"]["MessageRetentionPeriod"] == 1209600


def test_queue_names_follow_convention(resources):
    names = sorted(_render(q["Properties"]["QueueName"]) for q in _of_type(resources, "AWS::SQS::Queue").values())
    assert names == [
        "slh-migration-${Client}-sync-commands", "slh-migration-${Client}-sync-commands-dlq",
        "slh-migration-${Client}-sync-results", "slh-migration-${Client}-sync-results-dlq",
    ]


def test_queue_policies_deny_non_tls_requests(resources):
    queues = _of_type(resources, "AWS::SQS::Queue")
    live = {n for n, q in queues.items() if "RedrivePolicy" in q["Properties"]}
    policies = _of_type(resources, "AWS::SQS::QueuePolicy")
    covered = set()
    for policy in policies.values():
        (stmt,) = _statements(policy["Properties"]["PolicyDocument"])
        assert stmt["Effect"] == "Deny"
        assert stmt["Principal"] == "*"
        assert stmt["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
        (queue_ref,) = policy["Properties"]["Queues"]
        covered.add(queue_ref["Ref"])
        assert _render(stmt["Resource"]) == "${%s.Arn}" % queue_ref["Ref"]
    assert covered >= live


# ---------------------------------------------------------------- state table
def test_state_table_pitr_and_sse(resources):
    table = _one(resources, "AWS::DynamoDB::Table")
    props = table["Properties"]
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"] is True
    assert props["SSESpecification"]["SSEEnabled"] is True
    assert props["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"},
    ]
    assert {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]} == {"pk": "S", "sk": "S"}
    assert _render(props["TableName"]) == "slh-migration-${Client}-sync-state"


def test_state_table_survives_stack_delete(resources):
    table = _one(resources, "AWS::DynamoDB::Table")
    assert table["DeletionPolicy"] == "Retain"
    assert table["UpdateReplacePolicy"] == "Retain"
    assert table["Properties"]["DeletionProtectionEnabled"] is True


# ---------------------------------------------------------------- task role
def test_task_role_ssm_limited_to_box(resources):
    by_action = _by_action(_task_role_policy(resources))
    instance = "arn:aws:ec2:${AWS::Region}:${AWS::AccountId}:instance/${BoxInstanceId}"
    document = "arn:aws:ssm:${AWS::Region}::document/AWS-RunShellScript"
    assert by_action["ssm:SendCommand"] == [("Allow", [instance, document], None)]
    assert by_action["ssm:GetCommandInvocation"] == [("Allow", ["*"], None)]
    assert by_action["ssm:DescribeInstanceInformation"] == [("Allow", ["*"], None)]   # Box.ensure_running
    assert {a for a in by_action if a.startswith("ssm:")} == {
        "ssm:SendCommand", "ssm:GetCommandInvocation", "ssm:DescribeInstanceInformation",
    }


def test_task_role_ec2_start_tag_conditioned(resources):
    by_action = _by_action(_task_role_policy(resources))
    instance = "arn:aws:ec2:${AWS::Region}:${AWS::AccountId}:instance/${BoxInstanceId}"
    tagged = {"StringEquals": {"aws:ResourceTag/Workload": "data-migration"}}
    assert by_action["ec2:StartInstances"] == [("Allow", [instance], tagged)]
    assert by_action["ec2:DescribeInstances"] == [("Allow", ["*"], None)]
    assert {a for a in by_action if a.startswith("ec2:")} == {"ec2:StartInstances", "ec2:DescribeInstances"}   # never stops


def test_task_role_and_boundary_grant_no_secret_read(resources):
    """The controller never calls Secrets Manager (the box reads its own sa password)."""
    assert not {a for a in _by_action(_task_role_policy(resources)) if a.startswith("secretsmanager:")}
    doc = json.loads(BOUNDARY_JSON.read_text(encoding="utf-8"))
    assert not {a for s in doc["Statement"] for a in _actions(s) if a.startswith("secretsmanager:")}
    assert not _boundary_allows("ec2:StopInstances") and not _boundary_allows("dynamodb:DeleteItem")
    assert "BoxSaSecretArn" not in (AWS_DIR / "deploy.ps1").read_text(encoding="utf-8")


def test_task_role_sqs_dynamodb_s3_scoped(resources):
    by_action = _by_action(_task_role_policy(resources))
    assert by_action["sqs:SendMessage"] == [("Allow", ["${CommandsQueue.Arn}"], None)]
    for action in ("sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"):
        assert by_action[action] == [("Allow", ["${ResultsQueue.Arn}"], None)]
    assert {a for a in by_action if a.startswith("sqs:")} == {
        "sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes",
    }
    ddb = _state_store_dynamodb_actions()                     # exactly what the StateStore calls, nothing more
    assert {a for a in by_action if a.startswith("dynamodb:")} == ddb
    for action in ddb:
        assert by_action[action] == [("Allow", ["${StateTable.Arn}"], None)]
    objects = ["arn:aws:s3:::${Bucket}/${S3Folder}/sync/*", "arn:aws:s3:::${Bucket}/${S3Folder}/athena-loads/*"]
    extracts = ["arn:aws:s3:::${Bucket}/${S3Folder}/extracts/*"]   # the ETL export the load builder reads: read only
    # s3:GetObject also authorises HeadObject: etl-done reads the export marker's LastModified (no s3:HeadObject action exists)
    assert by_action["s3:GetObject"] == [("Allow", objects, None), ("Allow", extracts, None)]
    assert "s3:HeadObject" not in by_action
    assert by_action["s3:PutObject"] == [("Allow", objects, None)]
    ((effect, bucket, condition),) = by_action["s3:ListBucket"]
    assert (effect, bucket) == ("Allow", ["arn:aws:s3:::${Bucket}"])
    prefixes = condition["StringLike"]["s3:prefix"]
    assert sorted(_render(p) for p in prefixes) == ["${S3Folder}/athena-loads/*", "${S3Folder}/extracts/*", "${S3Folder}/sync/*"]
    assert {a for a in by_action if a.startswith("s3:")} == {"s3:GetObject", "s3:PutObject", "s3:ListBucket"}


def test_no_wildcard_actions_and_only_documented_wildcard_resources(resources):
    agent = _statements(_one(resources, "AWS::IAM::ManagedPolicy")["Properties"]["PolicyDocument"])
    task = _statements(_task_role_policy(resources))
    for stmt in agent + task:
        assert stmt["Effect"] == "Allow"
        assert all("*" not in a for a in _actions(stmt)), stmt
    star_actions = sorted(a for s in agent + task if "*" in _resources_of(s) for a in _actions(s))
    assert star_actions == ["ec2:DescribeInstances", "ssm:DescribeInstanceInformation", "ssm:GetCommandInvocation"]


def test_wildcard_resource_exceptions_are_commented_in_the_template():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert re.search(r"(?i)GetCommandInvocation.*(resource-level|not support)", text, re.S)
    assert re.search(r"(?i)DescribeInstances.*(resource-level|not support)", text, re.S)
    assert re.search(r"(?i)DescribeInstanceInformation.*(resource-level|not support)", text, re.S)


def test_assume_role_principals(resources):
    task = _one(resources, "AWS::IAM::Role", "TaskRole")["Properties"]
    execution = _one(resources, "AWS::IAM::Role", "ExecutionRole")["Properties"]
    for props in (task, execution):
        (stmt,) = props["AssumeRolePolicyDocument"]["Statement"]
        assert stmt["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
        assert stmt["Action"] == "sts:AssumeRole"
        assert re.fullmatch(r"slh-migration-\$\{Client\}-sync-[a-z-]+", _render(props["RoleName"]))


def test_execution_role_only_pulls_this_repo_and_writes_this_log_group(resources):
    by_action = _by_action(_execution_role_policy(resources))
    assert by_action["ecr:GetAuthorizationToken"] == [("Allow", ["*"], None)]  # does not support resource-level scoping
    for action in ("ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"):
        assert by_action[action] == [("Allow", ["${Repository.Arn}"], None)]
    for action in ("logs:CreateLogStream", "logs:PutLogEvents"):
        assert by_action[action] == [("Allow", ["${LogGroup.Arn}"], None)]
    assert set(by_action) == {
        "ecr:GetAuthorizationToken", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability",
        "logs:CreateLogStream", "logs:PutLogEvents",
    }


# ---------------------------------------------------------------- ECR, logs, ECS
def test_ecr_repository_scan_on_push_keep_ten(resources):
    repo = _one(resources, "AWS::ECR::Repository")["Properties"]
    assert repo["ImageScanningConfiguration"] == {"ScanOnPush": True}
    assert repo["EmptyOnDelete"] is True
    (rule,) = json.loads(repo["LifecyclePolicy"]["LifecyclePolicyText"])["rules"]
    assert rule["selection"]["countType"] == "imageCountMoreThan"
    assert rule["selection"]["countNumber"] == 10
    assert rule["action"] == {"type": "expire"}
    assert _render(repo["RepositoryName"]).startswith("slh-migration-${Client}-sync-")


def test_log_group_retention_ninety_days(resources):
    group = _one(resources, "AWS::Logs::LogGroup")["Properties"]
    assert group["RetentionInDays"] == 90
    assert _render(group["LogGroupName"]).startswith("/slh-migration/")


def test_task_definition_fargate_size_and_container_hardening(resources):
    task = _one(resources, "AWS::ECS::TaskDefinition")["Properties"]
    assert task["Cpu"] == "1024" and task["Memory"] == "2048"
    assert task["RequiresCompatibilities"] == ["FARGATE"] and task["NetworkMode"] == "awsvpc"
    assert task["TaskRoleArn"] == {"Fn::GetAtt": ["TaskRole", "Arn"]}
    assert task["ExecutionRoleArn"] == {"Fn::GetAtt": ["ExecutionRole", "Arn"]}
    (container,) = task["ContainerDefinitions"]
    assert container["ReadonlyRootFilesystem"] is True
    assert container["User"] not in ("0", "root", "0:0") and re.fullmatch(r"[1-9]\d*(:[1-9]\d*)?", container["User"])
    log = container["LogConfiguration"]
    assert log["LogDriver"] == "awslogs"
    assert log["Options"]["awslogs-group"] == {"Ref": "LogGroup"}
    assert log["Options"]["awslogs-region"] == {"Ref": "AWS::Region"}
    assert _render(container["Image"]) == "${Repository.RepositoryUri}:${ImageTag}"


def test_container_environment_has_references_only_no_secret_values(resources):
    (container,) = _one(resources, "AWS::ECS::TaskDefinition")["Properties"]["ContainerDefinitions"]
    env = {e["Name"]: _render(e["Value"]) for e in container["Environment"]}
    assert env == {
        "SYNC_CLIENT": "${S3Folder}", "SYNC_BUCKET": "${Bucket}", "SYNC_COMMAND_QUEUE_URL": "${CommandsQueue}",
        "SYNC_RESULT_QUEUE_URL": "${ResultsQueue}", "SYNC_STATE_TABLE": "${StateTable}",
        "SYNC_BOX_INSTANCE_ID": "${BoxInstanceId}", "SYNC_INTERVAL_HOURS": "${SyncIntervalHours}", "AWS_REGION": "${AWS::Region}",
    }
    assert "Secrets" not in container


def test_service_desired_zero_rootfs_readonly(resources):
    service = _one(resources, "AWS::ECS::Service")["Properties"]
    assert service["DesiredCount"] == 0
    assert service["LaunchType"] == "FARGATE"
    assert service["Cluster"] == {"Ref": "ClusterArn"}
    vpc = service["NetworkConfiguration"]["AwsvpcConfiguration"]
    assert vpc["AssignPublicIp"] == "DISABLED"
    assert vpc["Subnets"] == {"Ref": "SubnetIds"}
    assert vpc["SecurityGroups"] == [{"Ref": "SecurityGroupId"}]
    (container,) = _one(resources, "AWS::ECS::TaskDefinition")["Properties"]["ContainerDefinitions"]
    assert container["ReadonlyRootFilesystem"] is True


# ---------------------------------------------------------------- tags
def test_every_resource_tagged_phi_and_workload(resources):
    for name, resource in resources.items():
        if resource["Type"] in NON_TAGGABLE_TYPES:
            continue
        tags = _tags(resource)
        for key, value in REQUIRED_TAGS.items():
            assert tags.get(key) == value, f"{name}: tag {key}"
        assert {"Name", "Owner", "ExpiresOn", "ManagedBy"} <= set(tags), name
        assert tags["Owner"] == "${Owner}" and tags["ExpiresOn"] == "${ExpiresOn}"


# ---------------------------------------------------------------- deployer policy
_ACCT_REGION = f"{REGION}:{ACCOUNT}"
_ALLOWED_RESOURCE = re.compile(
    rf"arn:aws:(sqs:{_ACCT_REGION}:slh-migration-\*"
    rf"|dynamodb:{_ACCT_REGION}:table/slh-migration-\*"
    rf"|iam::{ACCOUNT}:(policy/slh-migration-\*-sync-\*|role/slh-migration-\*-sync-\*)"
    rf"|ecr:{_ACCT_REGION}:repository/slh-migration-\*"
    rf"|logs:{_ACCT_REGION}:log-group:/slh-migration/\*(:log-stream:\*)?"
    rf"|ecs:{_ACCT_REGION}:(service/\*/slh-migration-\*|task-definition/slh-migration-\*:\*))"
)
_LOG_GROUPS_ANY = f"arn:aws:logs:{_ACCT_REGION}:log-group:*"
BOUNDARY_ARN = f"arn:aws:iam::{ACCOUNT}:policy/slh-migration-sync-boundary"
BOUNDARY_JSON = AWS_DIR / "sync-boundary-policy.json"
AGENT_BOUNDARY_JSON = AWS_DIR / "sync-agent-boundary-policy.json"
AGENT_USER_JSON = AWS_DIR / "sync-agent-user-policy.json"
_ECS_TASK_ARN = f"arn:aws:ecs:{_ACCT_REGION}:task/*/*"
_ECS_UNSCOPABLE = {"ecs:RegisterTaskDefinition", "ecs:DeregisterTaskDefinition", "ecs:DescribeTaskDefinition"}


def _sync_statements(deployer):
    stmts = [s for s in deployer["Statement"] if s["Sid"].startswith("Sync")]
    assert stmts, "no Sync* statements in deployer-policy.json"
    return stmts


def _allow_statements(deployer):
    return [s for s in _sync_statements(deployer) if s["Effect"] == "Allow"]


def test_deployer_additions_only_on_slh_migration_names(deployer):
    for stmt in _allow_statements(deployer):
        assert stmt["Effect"] == "Allow"
        assert all("*" not in a.split(":", 1)[1] for a in _actions(stmt)), stmt["Sid"]
        resources = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
        for resource in resources:
            if resource == "*":
                assert (set(_actions(stmt)) <= _ECS_UNSCOPABLE | {"ecr:GetAuthorizationToken"}
                        or "kms:ViaService" in json.dumps(stmt["Condition"])), stmt["Sid"]
            elif resource == _LOG_GROUPS_ANY:
                assert stmt["Sid"] == "SyncLogGroupsDescribe" and _actions(stmt) == ["logs:DescribeLogGroups"]
            elif resource == _ECS_TASK_ARN:
                assert "ecs:cluster" in json.dumps(stmt["Condition"]), stmt["Sid"]
            else:
                assert _ALLOWED_RESOURCE.fullmatch(resource), f"{stmt['Sid']}: {resource}"


def test_deployer_covers_the_brief_actions(deployer):
    granted = {a for s in _allow_statements(deployer) for a in _actions(s)}
    brief = {
        "sqs:CreateQueue", "sqs:DeleteQueue", "sqs:SetQueueAttributes", "sqs:GetQueueAttributes", "sqs:TagQueue",
        "dynamodb:CreateTable", "dynamodb:DeleteTable", "dynamodb:DescribeTable", "dynamodb:UpdateTable",
        "dynamodb:UpdateContinuousBackups", "dynamodb:TagResource",
        "iam:CreatePolicy", "iam:DeletePolicy", "iam:GetPolicy", "iam:CreatePolicyVersion", "iam:DeletePolicyVersion",
        "iam:ListPolicyVersions",
        "ecr:CreateRepository", "ecr:DeleteRepository", "ecr:DescribeRepositories",
        "logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:PutRetentionPolicy",
        "ecs:RegisterTaskDefinition", "ecs:DeregisterTaskDefinition", "ecs:CreateService", "ecs:UpdateService",
        "ecs:DeleteService", "ecs:DescribeServices", "ecs:RunTask", "ecs:DescribeTasks", "iam:PassRole",
    }
    assert brief <= granted


def test_deployer_pass_role_only_to_ecs_tasks(deployer):
    (stmt,) = [s for s in _allow_statements(deployer) if "iam:PassRole" in _actions(s)]
    assert _actions(stmt) == ["iam:PassRole"]
    assert stmt["Resource"] == f"arn:aws:iam::{ACCOUNT}:role/slh-migration-*-sync-*"
    assert stmt["Condition"] == {"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}}


def test_deployer_ecs_unscoped_actions_are_only_task_definitions(deployer):
    star = [s for s in _allow_statements(deployer) if s["Resource"] == "*" and any(a.startswith("ecs:") for a in _actions(s))]
    assert {a for s in star for a in _actions(s)} == _ECS_UNSCOPABLE


def test_deployer_policy_is_valid_and_existing_statements_are_untouched(deployer):
    sids = [s["Sid"] for s in deployer["Statement"]]
    assert len(sids) == len(set(sids))
    assert {"CloudFormationMigrationStacksOnly", "SharedBucketObjects", "Leftovers"} <= set(sids)


def test_deployer_describe_log_groups_is_its_own_account_level_statement(deployer):
    by_sid = {s["Sid"]: s for s in _sync_statements(deployer)}
    assert by_sid["SyncLogGroupsDescribe"]["Resource"] == _LOG_GROUPS_ANY
    assert _actions(by_sid["SyncLogGroupsDescribe"]) == ["logs:DescribeLogGroups"]
    assert "logs:DescribeLogGroups" not in _actions(by_sid["SyncLogGroups"])


def test_deployer_has_read_only_handler_permissions(deployer):
    granted = {a: s["Resource"] for s in _allow_statements(deployer) for a in _actions(s)}
    for action in ("dynamodb:DescribeContributorInsights", "dynamodb:DescribeKinesisStreamingDestination",
                   "dynamodb:GetResourcePolicy"):
        assert granted[action] == f"arn:aws:dynamodb:{_ACCT_REGION}:table/slh-migration-*"
    assert granted["ecr:GetRepositoryPolicy"] == f"arn:aws:ecr:{_ACCT_REGION}:repository/slh-migration-*"
    for action in ("iam:GetPolicyVersion", "iam:ListEntitiesForPolicy"):
        assert granted[action] == f"arn:aws:iam::{ACCOUNT}:policy/slh-migration-*-sync-*"
    assert granted["iam:ListInstanceProfilesForRole"] == f"arn:aws:iam::{ACCOUNT}:role/slh-migration-*-sync-*"


# ---------------------------------------------------------------- permissions boundary (privilege escalation guard)
_BOUNDED_ROLE_ACTIONS = {
    "iam:CreateRole", "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy",
}


_SYNC_ROLE_NAMES = (
    "slh-migration-oregano-sync-task-role",
    "slh-migration-oregano-sync-x-ec2-instance-role",   # also matches the pre-existing EC2 role statement
    "slh-migration-oregano-sync-ec2-instance-role",
)
_BOUNDARY_CONDITION = {"StringEquals": {"iam:PermissionsBoundary": BOUNDARY_ARN}}
_GUARD_CONDITION = {"StringNotEquals": {"iam:PermissionsBoundary": BOUNDARY_ARN}}


def _list(value):
    return value if isinstance(value, list) else [value]


def _deny_by_sid(deployer, sid):
    (stmt,) = [s for s in deployer["Statement"] if s["Sid"] == sid and s["Effect"] == "Deny"]
    return stmt


def test_deployer_cannot_create_unbounded_roles(deployer):
    guard = _deny_by_sid(deployer, "SyncDenyUnboundedRoleAuthoring")
    sample_arns = [f"arn:aws:iam::{ACCOUNT}:role/{name}" for name in _SYNC_ROLE_NAMES]
    seen = set()
    for stmt in deployer["Statement"]:
        if stmt["Effect"] != "Allow":
            continue
        actions = {a for a in _actions(stmt) if a in _BOUNDED_ROLE_ACTIONS or a in ("iam:*", "*")}
        reachable = [r for r in _list(stmt["Resource"]) if any(fnmatch.fnmatchcase(arn, r) for arn in sample_arns)]
        if not actions or not reachable:
            continue
        for action in actions:
            covered_by_guard = action in _actions(guard) and all(
                any(fnmatch.fnmatchcase(arn, r) for r in _list(guard["Resource"]))
                for arn in sample_arns if any(fnmatch.fnmatchcase(arn, x) for x in reachable))
            assert stmt.get("Condition") == _BOUNDARY_CONDITION or covered_by_guard, (stmt["Sid"], action)
        seen |= actions
    assert {"iam:CreateRole", "iam:PutRolePolicy"} <= seen
    granted = {a for s in _allow_statements(deployer) for a in _actions(s)}
    assert not granted & {"iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary", "iam:CreateUser"}
    change = _deny_by_sid(deployer, "SyncDenyBoundaryChange")
    assert set(_actions(change)) == {"iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary"}
    assert change["Resource"] == f"arn:aws:iam::{ACCOUNT}:role/slh-migration-*-sync-*"


def test_unbounded_role_guard_is_a_deny_with_exact_condition(deployer):
    guard = _deny_by_sid(deployer, "SyncDenyUnboundedRoleAuthoring")
    assert set(_actions(guard)) == _BOUNDED_ROLE_ACTIONS
    assert guard["Resource"] == f"arn:aws:iam::{ACCOUNT}:role/slh-migration-*-sync-*"
    assert guard["Condition"] == _GUARD_CONDITION


def test_guard_covers_the_ec2_role_name_bypass(deployer):
    guard = _deny_by_sid(deployer, "SyncDenyUnboundedRoleAuthoring")
    bypass = f"arn:aws:iam::{ACCOUNT}:role/slh-migration-oregano-sync-x-ec2-instance-role"
    legacy = [s for s in deployer["Statement"] if s["Sid"] == "IamRoleAndProfileByNamePattern"]
    assert any(fnmatch.fnmatchcase(bypass, r) for s in legacy for r in _list(s["Resource"])), "bypass premise"
    assert fnmatch.fnmatchcase(bypass, guard["Resource"])


def test_update_assume_role_policy_is_granted_nowhere(deployer):
    granted = {a for s in deployer["Statement"] if s["Effect"] == "Allow" for a in _actions(s)}
    assert "iam:UpdateAssumeRolePolicy" not in granted


def _agent_s3_reads(doc):
    """Resources of every statement that grants s3:GetObject."""
    return [r for s in doc["Statement"] if "s3:GetObject" in _actions(s) for r in _list(s["Resource"])]


def _grants(doc):
    """(action, resource) pairs of every Allow statement."""
    return {(a, r) for s in doc["Statement"] if s["Effect"] == "Allow" for a in _actions(s) for r in _list(s["Resource"])}


OPERATOR_ACTIONS = {"sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility",
                    "sqs:GetQueueAttributes", "s3:GetObject", "s3:PutObject", "s3:ListBucket"}


def _single_user_rules(doc, folder):
    """One user runs the agent and our operator tools: it may read only inside the client folder (query packs, reports,
    extract batches and other migration files), write only its sync/ uploads and query packs (agent releases included:
    query-packs/agent-releases/), list only packs and reports, and never delete, purge or use wildcards."""
    grants = _grants(doc)
    allowed = {a for a, _ in grants}
    assert allowed <= AGENT_ACTIONS_COMMANDS | AGENT_ACTIONS_RESULTS | AGENT_ACTIONS_S3 | AGENT_ACTIONS_PACKS | OPERATOR_ACTIONS
    assert not allowed & {"s3:DeleteObject", "sqs:PurgeQueue", "sqs:DeleteQueue"} and all("*" not in a for a in allowed)
    assert all(r != "*" for _, r in grants)
    reads = [r for a, r in grants if a == "s3:GetObject"]
    assert reads and all(r.endswith((f"{folder}/query-packs/*", f"{folder}/*")) for r in reads)
    buckets = {r.split(":::")[1].split("/")[0] for r in reads if r.endswith(f"{folder}/*") and "query-packs" not in r}
    assert buckets == {"slh-rpa-intg", "slh-rpa"}                                  # operator reads the whole client folder
    writes = [r for a, r in grants if a == "s3:PutObject"]
    assert writes and all(r.endswith((f"{folder}/sync/*", f"{folder}/query-packs/*")) for r in writes)
    for stmt in doc["Statement"]:
        if "s3:ListBucket" in _actions(stmt):
            assert stmt["Condition"]["StringLike"]["s3:prefix"] == [f"{folder}/query-packs/*", f"{folder}/sync/reports/*"]


def test_agent_boundary_policy_caps_the_single_user():
    doc = json.loads(AGENT_BOUNDARY_JSON.read_text(encoding="utf-8"))
    _single_user_rules(doc, "migration/*")
    for stmt in doc["Statement"]:
        for resource in _list(stmt["Resource"]):
            assert "slh-migration-" in resource or resource.startswith("arn:aws:s3:::slh-rpa")


def test_agent_user_policy_is_agent_plus_operator_only():
    doc = json.loads(AGENT_USER_JSON.read_text(encoding="utf-8"))
    _single_user_rules(doc, "migration/Oregon")
    grants = _grants(doc)
    commands = "arn:aws:sqs:us-east-1:366218099789:slh-migration-oregano-sync-commands"
    results = "arn:aws:sqs:us-east-1:366218099789:slh-migration-oregano-sync-results"
    assert {r for a, r in grants if a == "sqs:ReceiveMessage"} == {commands, results}
    assert {r for a, r in grants if a == "sqs:SendMessage"} == {commands, results}
    for action in {a for a, _ in grants}:          # the boundary must allow everything the policy grants
        assert action in {a for a, _ in _grants(json.loads(AGENT_BOUNDARY_JSON.read_text(encoding="utf-8")))}


def test_agent_releases_need_no_grant_of_their_own():
    """Releases live under <client>/query-packs/agent-releases/ (agent_release.release_prefix): the existing query-packs
    grants let the operator publish and list them and the agent read them, so no policy names agent-releases."""
    for path in (AGENT_USER_JSON, AGENT_BOUNDARY_JSON):
        assert "agent-releases" not in path.read_text(encoding="utf-8")
    user = json.loads(AGENT_USER_JSON.read_text(encoding="utf-8"))
    for action in ("s3:PutObject", "s3:GetObject"):
        granted = {r for a, r in _grants(user) if a == action}
        assert {f"arn:aws:s3:::{b}/migration/Oregon/query-packs/*" for b in ("slh-rpa-intg", "slh-rpa")} <= granted
    listed = [s["Condition"]["StringLike"]["s3:prefix"] for s in user["Statement"] if "s3:ListBucket" in _actions(s)]
    assert listed and all("migration/Oregon/query-packs/*" in prefixes for prefixes in listed)


def test_deployer_cannot_touch_the_boundary_policy(deployer):
    for stmt in _allow_statements(deployer):
        if not any(fnmatch.fnmatchcase(a, "iam:*Policy*") for a in _actions(stmt)):
            continue
        resources = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
        assert not any(fnmatch.fnmatchcase(BOUNDARY_ARN, r) for r in resources), stmt["Sid"]


def test_roles_have_permissions_boundary(resources, template):
    assert template["Parameters"]["PermissionsBoundaryArn"]["Default"] == BOUNDARY_ARN
    for name in ("TaskRole", "ExecutionRole"):
        role = _one(resources, "AWS::IAM::Role", name)
        assert role["Properties"]["PermissionsBoundary"] == {"Ref": "PermissionsBoundaryArn"}


def test_boundary_policy_is_valid_and_not_wildcard():
    doc = json.loads(BOUNDARY_JSON.read_text(encoding="utf-8"))
    for stmt in doc["Statement"]:
        assert stmt["Effect"] == "Allow"
        for action in _actions(stmt):
            assert "*" not in action and not action.startswith("iam:"), action


def test_boundary_covers_every_task_and_execution_role_action(resources):
    doc = json.loads(BOUNDARY_JSON.read_text(encoding="utf-8"))
    allowed = {a for s in doc["Statement"] for a in _actions(s)}
    used = {a for d in (_task_role_policy(resources), _execution_role_policy(resources))
            for s in _statements(d) for a in _actions(s)}
    assert used <= allowed, used - allowed


STATE_STORE_PY = AWS_DIR.parent / "oregon_sync" / "controller" / "state.py"


def _state_store_dynamodb_actions():
    """dynamodb:<Action> of every low-level client call in the controller's StateStore (self._ddb.<method>(...))."""
    methods = set(re.findall(r"self\._ddb\.(\w+)\(", STATE_STORE_PY.read_text(encoding="utf-8")))
    return {"dynamodb:" + "".join(part.capitalize() for part in m.split("_")) for m in methods}


def test_task_role_and_boundary_allow_every_state_store_dynamodb_call(resources):
    used = _state_store_dynamodb_actions()
    assert {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"} <= used  # the scan works
    assert "dynamodb:BatchWriteItem" not in used and not _boundary_allows("dynamodb:BatchWriteItem")   # no PATIENT# items
    by_action = _by_action(_task_role_policy(resources))
    for action in sorted(used):
        assert by_action.get(action) == [("Allow", ["${StateTable.Arn}"], None)], action
    doc = json.loads(BOUNDARY_JSON.read_text(encoding="utf-8"))
    table = f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/slh-migration-*"
    allowed = {a for stmt in doc["Statement"] if stmt["Effect"] == "Allow" and table in _list(stmt["Resource"])
               for a in _actions(stmt)}
    assert used <= allowed, used - allowed


BOX_PY = AWS_DIR.parent / "oregon_sync" / "controller" / "box.py"
MAIN_PY = AWS_DIR.parent / "oregon_sync" / "controller" / "main.py"
# S3 client methods of the controller's adapters -> the IAM actions that authorize them
S3_METHOD_ACTIONS = {"get_object": {"s3:GetObject"}, "put_object": {"s3:PutObject"}, "head_object": {"s3:GetObject"},
                     "copy_object": {"s3:GetObject", "s3:PutObject"}, "get_paginator": {"s3:ListBucket"}}


def _client_calls(path, attribute):
    """Method names of every low-level client call self.<attribute>.<method>(...) in a module."""
    return set(re.findall(rf"self\.{attribute}\.(\w+)\(", path.read_text(encoding="utf-8")))


def _camel(method):
    return "".join(part.capitalize() for part in method.split("_"))


def _boundary_allows(action, resource=None):
    doc = json.loads(BOUNDARY_JSON.read_text(encoding="utf-8"))
    for stmt in doc["Statement"]:
        if stmt["Effect"] == "Allow" and action in _actions(stmt):
            if resource is None or any(fnmatch.fnmatchcase(resource, r) for r in _list(stmt["Resource"])):
                return True
    return False


def test_task_role_and_boundary_allow_every_box_call(resources):
    used = ({f"ssm:{_camel(m)}" for m in _client_calls(BOX_PY, "_ssm")}
            | {f"ec2:{_camel(m)}" for m in _client_calls(BOX_PY, "_ec2")})
    assert used == {"ssm:SendCommand", "ssm:GetCommandInvocation", "ssm:DescribeInstanceInformation",
                    "ec2:DescribeInstances", "ec2:StartInstances"}   # the scan works
    by_action = _by_action(_task_role_policy(resources))
    for action in sorted(used):
        assert by_action.get(action), action
        assert _boundary_allows(action), action


def test_task_role_and_boundary_allow_every_s3_call_of_the_adapter_and_load_builder(resources):
    methods = _client_calls(MAIN_PY, "_s3")
    assert set(S3_METHOD_ACTIONS) >= methods >= {"get_object", "put_object", "copy_object", "get_paginator"}
    used = set().union(*(S3_METHOD_ACTIONS[m] for m in methods))
    granted = _by_action(_task_role_policy(resources))
    folder = "migration/Oregon"                          # the client folder inside the testing / production bucket
    reads = (f"{folder}/sync/x", f"{folder}/athena-loads/L001/x", f"{folder}/extracts/run_7/demographicsmatch.csv")
    writes = (f"{folder}/athena-loads/L001/x",)

    def allows(action, key, bucket):
        arn = f"arn:aws:s3:::{bucket}/{key}"
        role = any(fnmatch.fnmatchcase(arn, r.replace("${Bucket}", bucket).replace("${S3Folder}", folder))
                   for effect, res, _cond in granted.get(action, []) for r in res)
        return role and _boundary_allows(action, arn)

    for bucket in ("slh-rpa-intg", "slh-rpa"):
        assert all(allows("s3:GetObject", k, bucket) for k in reads)
        assert all(allows("s3:PutObject", k, bucket) for k in writes)
        assert not allows("s3:PutObject", f"{folder}/extracts/run_7/demographicsmatch.csv", bucket)   # export: read-only
        assert not allows("s3:GetObject", "someone-else/data/x", bucket)                 # nothing outside the client folder
    assert "s3:ListBucket" in used and _boundary_allows("s3:ListBucket")
    doc = json.loads(BOUNDARY_JSON.read_text(encoding="utf-8"))
    (listing,) = [s for s in doc["Statement"] if "s3:ListBucket" in _actions(s)]
    assert "migration/*/extracts/*" in listing["Condition"]["StringLike"]["s3:prefix"]


BOX_TEMPLATE = AWS_DIR / "client-migration-source-db-stack.yaml"


def test_box_instance_role_reads_and_lists_the_sync_prefix_for_the_staging_load():
    box = yaml.load(BOX_TEMPLATE.read_text(encoding="utf-8"), Loader=_CfnLoader)
    (policy,) = box["Resources"]["InstanceRole"]["Properties"]["Policies"]
    unconditional = [s for s in _statements(policy["PolicyDocument"]) if "Fn::If" not in s]   # optional grants: !If
    by_action = _by_action({"Statement": unconditional})
    ((effect, (resource,), _),) = by_action["s3:GetObject"]
    key_pattern = resource[resource.index("/${ClientCode}/") + 1:].replace("${ClientCode}", "oregano")   # after the bucket
    assert effect == "Allow" and fnmatch.fnmatchcase("oregano/sync/R1/batches/B0001/pm/x.csv.gz", key_pattern)
    ((effect, _, condition),) = by_action["s3:ListBucket"]
    prefixes = [_render(p).replace("${ClientCode}", "oregano") for p in condition["StringLike"]["s3:prefix"]]
    assert effect == "Allow" and any(fnmatch.fnmatchcase("oregano/sync/R1/batches/B0001/", p) for p in prefixes)


# ---------------------------------------------------------------- service rollout and tag propagation
def test_service_never_runs_two_controllers(resources):
    config = _one(resources, "AWS::ECS::Service")["Properties"]["DeploymentConfiguration"]
    assert config["MaximumPercent"] == 100 and config["MinimumHealthyPercent"] == 0
    assert config["DeploymentCircuitBreaker"] == {"Enable": True, "Rollback": True}


def test_service_propagates_tags_to_tasks(resources):
    service = _one(resources, "AWS::ECS::Service")["Properties"]
    assert service["PropagateTags"] == "SERVICE"
    assert service["EnableECSManagedTags"] is True


# ---------------------------------------------------------------- deploy.ps1 / README guards
def test_teardown_sync_refuses_while_agent_policy_attached():
    text = (AWS_DIR / "deploy.ps1").read_text(encoding="utf-8")
    body = text[text.index("'teardown-sync' {"):text.index("  'teardown' {")]
    assert "list-entities-for-policy" in body and "AgentPolicyArn" in body
    assert body.index("list-entities-for-policy") < body.index("Read-Host")


def test_queue_depth_only_treats_missing_queue_as_not_found():
    text = (AWS_DIR / "deploy.ps1").read_text(encoding="utf-8")
    body = text[text.index("function Get-QueueDepth"):text.index("function Get-SyncQueueNames")]
    assert "NonExistentQueue" in body and "throw" in body


def test_readme_lines_within_130_characters():
    for number, line in enumerate((AWS_DIR / "README.md").read_text(encoding="utf-8").splitlines(), 1):
        assert len(line) <= 130, f"README.md:{number} is {len(line)} characters"



# ---------------------------------------------------------------- follow-up F3: operating the controller
_SYNC_LOG_GROUP = f"arn:aws:logs:{_ACCT_REGION}:log-group:/slh-migration/oregano-sync/controller"
_SYNC_REPOSITORY = f"arn:aws:ecr:{_ACCT_REGION}:repository/slh-migration-oregano-sync-controller"


def _deployer_allows(deployer, action, resource):
    return any(stmt["Effect"] == "Allow" and action in _actions(stmt)
               and any(fnmatch.fnmatchcase(resource, r) for r in _list(stmt["Resource"])) for stmt in deployer["Statement"])


def test_deployer_can_read_the_controller_logs(deployer):
    stream = _SYNC_LOG_GROUP + ":log-stream:controller/controller/0123456789abcdef"
    for action in ("logs:GetLogEvents", "logs:FilterLogEvents", "logs:DescribeLogStreams"):
        assert _deployer_allows(deployer, action, _SYNC_LOG_GROUP) or _deployer_allows(deployer, action, stream), action
    assert _deployer_allows(deployer, "logs:GetLogEvents", stream)
    assert not _deployer_allows(deployer, "logs:GetLogEvents", f"arn:aws:logs:{_ACCT_REGION}:log-group:/other/app")


def test_deployer_can_push_the_controller_image(deployer):
    assert _deployer_allows(deployer, "ecr:GetAuthorizationToken", "*")
    for action in ("ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
                   "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
                   "ecr:DescribeImages"):
        assert _deployer_allows(deployer, action, _SYNC_REPOSITORY), action
        assert not _deployer_allows(deployer, action, f"arn:aws:ecr:{_ACCT_REGION}:repository/other"), action


def test_deployer_can_run_one_off_controller_commands(deployer):
    assert _deployer_allows(deployer, "ecs:RunTask",
                            f"arn:aws:ecs:{_ACCT_REGION}:task-definition/slh-migration-oregano-sync-controller:7")
    assert _deployer_allows(deployer, "iam:PassRole", f"arn:aws:iam::{ACCOUNT}:role/slh-migration-oregano-sync-task-role")
    assert _deployer_allows(deployer, "ecs:DescribeServices",
                            f"arn:aws:ecs:{_ACCT_REGION}:service/cluster-a/slh-migration-oregano-sync-controller")


def test_deploy_ps1_runs_a_controller_sub_command_as_a_one_off_task():
    text = (AWS_DIR / "deploy.ps1").read_text(encoding="utf-8")
    assert "'sync-run'" in text.split("[ValidateSet(", 1)[1].split(")]", 1)[0]
    body = text[text.index("  'sync-run' {"):text.index("  'teardown-sync' {")]
    for needed in ("ecs run-task", "--overrides", "containerOverrides", "--network-configuration", "describe-services",
                   "logs tail"):
        assert needed in body, needed


def test_readme_documents_logs_image_push_and_one_off_commands_as_never_run():
    text = (AWS_DIR / "README.md").read_text(encoding="utf-8")
    section = text[text.index("### Operating the controller"):]
    for needed in ("aws logs tail", "ecr get-login-password", "docker push", "-Action sync-run", "never run"):
        assert needed in section, needed


# ---------------------------------------------------------------- final review minors 7c, 7d, 7f, 7k

def _sync_run_body():
    text = (AWS_DIR / "deploy.ps1").read_text(encoding="utf-8")
    return text[text.index("  'sync-run' {"):text.index("  'teardown-sync' {")]


def test_sync_run_fails_loudly_waits_for_the_task_and_prints_its_exit_code():
    body = _sync_run_body()
    assert "$run.failures" in body and "throw" in body            # a non-empty failures array or no task throws
    assert "ecs wait tasks-stopped" in body                         # bounded by the waiter (100 polls x 6 s)
    assert "ecs describe-tasks" in body and "exitCode" in body


def test_sync_run_refuses_a_second_controller_loop_and_confirms_decisions():
    body = _sync_run_body()
    assert re.search(r"\$tokens\[0\] -eq 'run'", body)             # the service already runs the loop
    assert "'approve-load', 'reject-load', 'fail-run'" in body
    assert "Read-Host \"Type the stack name '$SyncStack' to confirm\"" in body   # same typed confirmation as teardown-sync


def test_sync_interval_hours_is_a_stack_parameter_wired_to_the_container_and_deploy_ps1(template):
    param = template["Parameters"]["SyncIntervalHours"]
    assert (param["Type"], param["Default"], param["MinValue"], param["MaxValue"]) == ("Number", 24, 1, 168)
    text = (AWS_DIR / "deploy.ps1").read_text(encoding="utf-8")
    assert "[ValidateRange(1, 168)] [int]$SyncIntervalHours" in text and "SyncIntervalHours = " in text


def test_readme_counts_the_three_unscopable_task_role_actions_and_has_no_stale_push_sentence():
    text = (AWS_DIR / "README.md").read_text(encoding="utf-8")
    assert "Three task-role actions cannot be resource-scoped" in text and "ssm:DescribeInstanceInformation" in text
    assert "which are not in these statements" not in text


def test_gitignore_keeps_client_machine_preflight_output_out():
    assert "ehr_bridge/ona0067_*" in (AWS_DIR.parent / ".gitignore").read_text(encoding="utf-8").splitlines()


# ---------------------------------------------------------------- data buckets (slh-rpa-intg = testing, slh-rpa = production)
DATA_BUCKETS = ("slh-rpa-intg", "slh-rpa")
DATA_FOLDER = "migration/Oregon"


def _box_data_statements():
    box = yaml.load(BOX_TEMPLATE.read_text(encoding="utf-8"), Loader=_CfnLoader)
    (policy,) = box["Resources"]["InstanceRole"]["Properties"]["Policies"]
    out = []
    for s in _statements(policy["PolicyDocument"]):
        if "Fn::If" in s and s["Fn::If"][0] == "HasDataFolder":
            out.append(s["Fn::If"][1])
    return box, out


def _box_arns(stmt, bucket_test="slh-rpa-intg", bucket_prod="slh-rpa"):
    return [_render(r).replace("${DataBucketTest}", bucket_test).replace("${DataBucketProd}", bucket_prod)
            .replace("${DataFolder}", DATA_FOLDER).replace("${AWS::Partition}", "aws") for r in _list(stmt["Resource"])]


def test_box_may_read_the_client_folder_and_write_extracts_in_both_data_buckets():
    box, stmts = _box_data_statements()
    params = box["Parameters"]
    assert params["DataFolder"]["Default"] == "" and box["Conditions"]["HasDataFolder"]
    assert (params["DataBucketTest"]["Default"], params["DataBucketProd"]["Default"]) == DATA_BUCKETS
    by_sid = {s["Sid"]: s for s in stmts}
    assert set(by_sid) == {"ListDataFolderOnly", "ReadDataFolderOnly", "WriteExtractsToDataFolder"}
    for bucket in DATA_BUCKETS:
        read, write = _box_arns(by_sid["ReadDataFolderOnly"]), _box_arns(by_sid["WriteExtractsToDataFolder"])
        key = f"arn:aws:s3:::{bucket}/{DATA_FOLDER}"
        assert any(fnmatch.fnmatchcase(f"{key}/sync/R1/batches/B0001/pm/x.csv.gz", r) for r in read)
        assert any(fnmatch.fnmatchcase(f"{key}/inbound/ehr_mrn_crosswalk.csv", r) for r in read)
        assert any(fnmatch.fnmatchcase(f"{key}/extracts/run_19/demographicsmatch.csv", r) for r in write)
        assert not any(fnmatch.fnmatchcase(f"{key}/sync/x", r) for r in write)                    # extracts only
        assert not any(fnmatch.fnmatchcase(f"arn:aws:s3:::{bucket}/other-team/x", r) for r in read + write)
    assert _actions(by_sid["ReadDataFolderOnly"]) == ["s3:GetObject"]
    assert set(_actions(by_sid["WriteExtractsToDataFolder"])) == {"s3:PutObject", "s3:AbortMultipartUpload"}
    prefixes = [_render(p).replace("${DataFolder}", DATA_FOLDER)
                for p in by_sid["ListDataFolderOnly"]["Condition"]["StringLike"]["s3:prefix"]]
    assert sorted(prefixes) == [f"{DATA_FOLDER}/", f"{DATA_FOLDER}/*"]


def test_data_folder_grant_does_not_touch_the_instance_definition():
    """The new access is IAM only: UserData must not mention the data buckets (a UserData change interrupts the box)."""
    text = BOX_TEMPLATE.read_text(encoding="utf-8")
    start = text.index("        UserData:")
    assert "DataBucketTest" not in text[start:] and "DataFolder" not in text[start:]


def test_deployer_may_use_the_migration_folder_of_both_data_buckets(deployer):
    allowed = [(a, r) for s in deployer["Statement"] if s["Effect"] == "Allow"
               for a in _actions(s) for r in _list(s["Resource"])]
    for bucket in DATA_BUCKETS:
        for action in ("s3:GetObject", "s3:PutObject"):
            arn = f"arn:aws:s3:::{bucket}/{DATA_FOLDER}/extracts/run_19/demographicsmatch.csv"
            assert any(a == action and fnmatch.fnmatchcase(arn, r) for a, r in allowed), (bucket, action)
        assert not any(a.startswith("s3:") and fnmatch.fnmatchcase(f"arn:aws:s3:::{bucket}/other-team/x", r) for a, r in allowed)
        assert not any(a in ("s3:DeleteObject", "s3:*") and bucket in r for a, r in allowed)
        assert any(a == "s3:ListBucket" and r == f"arn:aws:s3:::{bucket}" for a, r in allowed)

