"""New client box: the standard names, validation, CloudFormation parameters/tags and a cost estimate.

Pure functions only (no AWS calls) so the rules are testable. The rules mirror client-migration-source-db-stack.yaml;
keep both in step. Naming convention: slh-migration-<client>-<source>-to-<target>[-component].
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

STORAGE_FILE = Path(__file__).resolve().parent / "storage.json"     # the ONE place the bucket and client folders are set
DATA_BUCKETS = ("slh-rpa-intg", "slh-rpa")                          # testing, production
_FOLDER = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}(/[A-Za-z][A-Za-z0-9_.-]{0,63}){0,3}")


def load_storage(path: Path = STORAGE_FILE) -> tuple[str, dict[str, str]]:
    """(bucket, {client code: folder inside the bucket}). Going live = change "bucket" to the production bucket."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    bucket, folders = doc.get("bucket"), doc.get("folders")
    if bucket not in DATA_BUCKETS:
        raise ValueError(f"storage.json: bucket must be one of {DATA_BUCKETS}")
    if not isinstance(folders, dict) or not folders or not all(
            isinstance(f, str) and _FOLDER.fullmatch(f) for f in folders.values()):
        raise ValueError("storage.json: folders must map a client code to a folder such as migration/Oregano")
    return bucket, dict(folders)


SHARED_BUCKET, CLIENT_FOLDERS = load_storage()


def data_root(client_code: str) -> str:
    """s3://<bucket>/<client folder>/ - every migration file of the client lives under it."""
    if client_code not in CLIENT_FOLDERS:
        raise ValueError(f"storage.json: no folder set for client {client_code}")
    return f"s3://{SHARED_BUCKET}/{CLIENT_FOLDERS[client_code]}/"


TEMPLATE_FILE = "client-migration-source-db-stack.yaml"
INSTANCE_TYPES = ("r6i.large", "r6i.xlarge", "r6i.2xlarge", "r5.large", "r5.xlarge")   # = template AllowedValues
SOURCE_SYSTEMS = ("athenapm",)          # athenaPractice PM; others (e.g. ecw, athenaflow) can be typed in
TARGET_SYSTEMS = ("athenaone",)

# Network defaults (same as deploy.ps1): SLH-All-vpc, SLH-Prod-1b-private, mumbai-vpn range, virginia pritunl VPN SG
DEFAULT_VPC = "vpc-db6e9cbf"
DEFAULT_SUBNET = "subnet-66abe94d"
DEFAULT_VPN_CIDR = "10.0.0.0/16"
DEFAULT_VPN_SERVER_SG = "sg-0277a89de77367492"

# us-east-1 on-demand list prices (USD) used only for the estimate shown before create
HOURLY = {"r6i.large": 0.126, "r6i.xlarge": 0.252, "r6i.2xlarge": 0.504, "r5.large": 0.126, "r5.xlarge": 0.252}
GP3_GB, GP3_IOPS, GP3_MBPS, ROOT_GB, HOURS = 0.08, 0.005, 0.04, 40, 730
TAG_VALUE = r"[\w .:/=+\-@]{1,256}"      # characters CloudFormation accepts in stack tag values


@dataclass
class ClientSpec:
    client_code: str
    client_name: str
    source_system: str = "athenapm"
    target_system: str = "athenaone"
    owner: str = ""
    expires_on: str = ""
    instance_type: str = "r6i.large"
    data_gb: int = 500
    staging: bool = True
    staging_gb: int = 200
    iops: int = 6000
    throughput: int = 500
    database: str = ""                   # empty = <source>_<client>
    vpc_id: str = DEFAULT_VPC
    subnet_id: str = DEFAULT_SUBNET
    vpn_cidr: str = DEFAULT_VPN_CIDR
    vpn_server_sg: str = DEFAULT_VPN_SERVER_SG
    backup_object: str = ""              # path of the .bak inside s3://<shared>/<client>/ - empty = no auto-restore

    @property
    def db_name(self) -> str:
        return self.database or f"{self.source_system}_{self.client_code}"


def normalize_code(text: str) -> str:
    """What a user types for a code -> lowercase letters/digits only ('athenaPM' / 'athena-pm' -> 'athenapm')."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def code_problem(label: str, value: str, low: int, high: int, example: str) -> str | None:
    """Specific message for a short code field, or None when valid."""
    if re.fullmatch(rf"[a-z0-9]{{{low},{high}}}", value):
        return None
    if not value:
        return f"{label}: required, e.g. {example}"
    if re.search(r"[^a-z0-9]", value):
        return f"{label}: '{value}' - use lowercase letters and digits only, e.g. {example}"
    return f"{label}: '{value}' is {len(value)} characters - must be {low}-{high} (keeps AWS names short), e.g. {example}"


def validate(s: ClientSpec, today: str | None = None) -> list[str]:
    """Every problem, one message per field (empty list = OK)."""
    today = today or date.today().isoformat()
    e = []
    e += [m for m in (code_problem("Client code", s.client_code, 2, 10, "oregano"),
                      code_problem("Source system", s.source_system, 2, 8, "athenapm"),
                      code_problem("Target system", s.target_system, 2, 9, "athenaone")) if m]
    if not re.fullmatch(TAG_VALUE, s.client_name.strip()):
        e.append("Client name: required; letters, digits, spaces and _ . : / = + - @ only (AWS tag rules)")
    if not re.fullmatch(TAG_VALUE, s.owner.strip()):
        e.append("Owner: required - team or person accountable for clean-up (AWS tag characters only)")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s.expires_on) or s.expires_on <= today:
        e.append("Expires on: a future date YYYY-MM-DD (when the box should be deleted)")
    if s.instance_type not in INSTANCE_TYPES:
        e.append(f"Instance type: one of {', '.join(INSTANCE_TYPES)}")
    if not 100 <= s.data_gb <= 4000:
        e.append("Database disk: 100-4000 GB")
    if s.staging and not 50 <= s.staging_gb <= 2000:
        e.append("Staging disk: 50-2000 GB")
    if s.staging and s.data_gb == s.staging_gb:
        e.append("Disk sizes must differ (the box tells the disks apart by size)")
    if not 3000 <= s.iops <= 16000 or not 125 <= s.throughput <= 1000:
        e.append("Disk performance: IOPS 3000-16000, throughput 125-1000 MB/s")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", s.db_name):
        e.append("Database name: letters, digits, underscore (max 64)")
    if not re.fullmatch(r"vpc-[0-9a-f]{8,17}", s.vpc_id) or not re.fullmatch(r"subnet-[0-9a-f]{8,17}", s.subnet_id):
        e.append("Network: VPC id vpc-... and subnet id subnet-...")
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}/\d{1,2}", s.vpn_cidr):
        e.append("VPN range: CIDR like 10.0.0.0/16")
    if s.vpn_server_sg and not re.fullmatch(r"sg-[0-9a-f]{8,17}", s.vpn_server_sg):
        e.append("VPN server security group: sg-... or empty")
    if s.backup_object and not re.fullmatch(r"[A-Za-z0-9!_.*()/-]+", s.backup_object):
        e.append("Backup file: path inside the client S3 folder, e.g. incoming/PM.bak")
    if len(standard_names(s)["IAM role"]) > 64:
        e.append("Names too long for IAM (64 chars) - shorten the client/source/target codes")
    return e


def standard_names(s: ClientSpec) -> dict[str, str]:
    base = f"slh-migration-{s.client_code}-{s.source_system}-to-{s.target_system}"
    return {
        "Stack": base,
        "EC2 instance": f"{base}-ec2-instance",
        "IAM role": f"{base}-ec2-instance-role",
        "Security group": f"{base}-sg-sqlserver-1433-from-vpn",
        "sa password secret": f"{base}/source-sqlserver-sa-password",
        "Project tag": f"slh-{s.client_code}-{s.source_system}-to-{s.target_system}-migration",
        "Database": s.db_name,
        "S3 folder": data_root(s.client_code) if s.client_code in CLIENT_FOLDERS else f"s3://{SHARED_BUCKET}/{s.client_code}/",
    }


def stack_parameters(s: ClientSpec) -> list[dict]:
    """CloudFormation parameters; empty optional values are left out so the template defaults apply."""
    p = {
        "ClientCode": s.client_code, "ClientName": s.client_name.strip(), "SourceSystem": s.source_system,
        "TargetSystem": s.target_system, "VpcId": s.vpc_id, "SubnetId": s.subnet_id, "VpnCidr": s.vpn_cidr,
        "VpnServerSecurityGroupId": s.vpn_server_sg, "InstanceType": s.instance_type, "DataVolumeGb": str(s.data_gb),
        "DataVolumeIops": str(s.iops), "DataVolumeThroughput": str(s.throughput),
        "CreateStagingVolume": "true" if s.staging else "false", "StagingVolumeGb": str(s.staging_gb),
        "BackupObject": s.backup_object, "DatabaseName": s.db_name, "OwnerTag": s.owner.strip(),
        "ExpiresOnTag": s.expires_on,
    }
    return [{"ParameterKey": k, "ParameterValue": v} for k, v in p.items() if v != ""]


def stack_tags(s: ClientSpec) -> list[dict]:
    t = {"Project": standard_names(s)["Project tag"], "Workload": "data-migration", "Client": s.client_name.strip(),
         "SourceSystem": s.source_system, "TargetSystem": s.target_system, "Environment": "migration",
         "Owner": s.owner.strip(), "ExpiresOn": s.expires_on, "DataClassification": "PHI", "ManagedBy": "CloudFormation"}
    return [{"Key": k, "Value": v} for k, v in t.items()]


def monthly_cost(instance_type: str, data_gb: int, staging_gb: int, staging: bool = True, iops: int = 6000,
                 throughput: int = 500) -> dict[str, float]:
    """Rough monthly USD while RUNNING 24x7 (SQL Server Developer edition is free). Stopped = disks only."""
    compute = HOURLY.get(instance_type, 0.0) * HOURS
    disks = (data_gb + ROOT_GB + (staging_gb if staging else 0)) * GP3_GB
    perf = max(0, iops - 3000) * GP3_IOPS + max(0, throughput - 125) * GP3_MBPS
    return {"compute": round(compute, 2), "disks": round(disks + perf, 2), "total": round(compute + disks + perf, 2),
            "stopped": round(disks + perf, 2)}


def risky_changes(changes: list[dict]) -> list[str]:
    """Logical ids a change set would replace/remove that hold the restored database (same guard as deploy.ps1)."""
    out = []
    for c in changes:
        r = c.get("ResourceChange", {})
        if (r.get("Replacement") in ("True", "Conditional") or r.get("Action") == "Remove") \
                and r.get("ResourceType") in ("AWS::EC2::Instance", "AWS::EC2::Volume") \
                and r.get("LogicalResourceId") != "StagingVolume":
            out.append(r.get("LogicalResourceId", "?"))
    return out
