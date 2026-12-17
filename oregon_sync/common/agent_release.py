"""Signed agent releases: the agent bundle zip plus a manifest signed with the query pack key, published by us to S3 and
verified by the agent's update_agent command before anything is installed. Shared by the publisher
(oregon_sync/tools/agent_release_tool.py), the agent (oregon_sync/agent/updater.py) and the launcher (version order).

    data = manifest_bytes(manifest_dict)        # canonical JSON (query_pack.manifest_bytes) - what is signed
    sig = sign(key, data)                       # HMAC-SHA256 over DOMAIN + data: a query pack signature never validates here
    verify(key, data, sig)                      # constant-time; False for any change, another key or a pack signature
    release = parse_release(data)               # Release; ReleaseError("RELEASE_INVALID") if anything is off
    rel = member_path("oregon_sync_agent/oregon_sync/agent/main.py")   # "oregon_sync/agent/main.py" or RELEASE_UNSAFE_PATH
    is_newer("2.10.0", "2.9.3")                 # True: numeric order of MAJOR.MINOR.PATCH (the running AGENT_VERSION)
    next_version("2.0.7", "enhancement")        # "2.1.0": fix -> PATCH+1, enhancement -> MINOR+1, feature -> MAJOR+1

A release version is the agent version (oregon_sync/agent/version.py AGENT_VERSION): semantic MAJOR.MINOR.PATCH, plain
numbers without leading zeros (one spelling per version, so one versions/<v> folder). Query packs keep YYYYMMDD.N.
S3 layout: <client folder>/query-packs/agent-releases/<version>/agent.zip, release.sig, release.json (uploaded last) - under
query-packs/ so the operator's existing PutObject / ListBucket grants cover it (no IAM change); "agent-releases" is never a
pack version, so no pack id can address it. A version is immutable. Standard library only: the launcher imports it."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from oregon_sync.common import keys
from oregon_sync.common import query_pack as qp

FORMAT = 1
KIND = "agent-release"
DOMAIN = b"agent-release\n"          # signed prefix: separates release signatures from query pack signatures
RELEASE, SIGNATURE, ZIP = "release.json", "release.sig", "agent.zip"
PARENT, FOLDER = "query-packs", "agent-releases"
BUMPS = ("fix", "enhancement", "feature")   # -> PATCH, MINOR, MAJOR (agent_release_tool build --bump)
ZIP_ROOT = "oregon_sync_agent"       # build_agent_bundle zips every file under this folder
ENTRY_POINT = "oregon_sync/agent/main.py"
REQUIREMENTS = "requirements.txt"
MAX_ZIP_BYTES = 64 << 20
MAX_FILES = 5000
MAX_FILE_BYTES = 32 << 20
MAX_TOTAL_BYTES = 256 << 20          # uncompressed: a zip bomb stops here
_DOC_KEYS = {"format", "kind", "version", "agent_version", "zip_sha256", "zip_bytes", "requirements_sha256", "files",
             "created_at"}
_SHA = re.compile(r"[0-9a-f]{64}")
_SEMVER = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})")
_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")

manifest_bytes = qp.manifest_bytes


class ReleaseError(ValueError):
    """A permanent refusal with a stable code (never a path, value or key)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Release:
    version: str
    agent_version: str              # == version: the AGENT_VERSION of the bundle inside
    zip_sha256: str
    zip_bytes: int
    requirements_sha256: str
    files: dict[str, str]           # bundle-relative POSIX path -> sha256 of every file in the zip
    created_at: str


# ---------- versions

def is_release_version(value: object) -> bool:
    """A semantic version MAJOR.MINOR.PATCH (e.g. "2.0.1")."""
    return isinstance(value, str) and bool(_SEMVER.fullmatch(value))


def version_key(version: str) -> tuple[int, int, int]:
    """Numeric sort key: "2.10.0" > "2.9.3". ValueError for anything but a release version."""
    match = _SEMVER.fullmatch(version) if isinstance(version, str) else None
    if not match:
        raise ValueError("invalid version")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def is_newer(candidate: str, running: str) -> bool:
    """candidate is a later version than running (the running agent's AGENT_VERSION, root bundle or release alike)."""
    return version_key(candidate) > version_key(running)


def next_version(current: str, bump: str) -> str:
    """The version after current: fix -> PATCH+1; enhancement -> MINOR+1, PATCH 0; feature -> MAJOR+1, MINOR and PATCH 0."""
    major, minor, patch = version_key(current)
    if bump == "fix":
        return f"{major}.{minor}.{patch + 1}"
    if bump == "enhancement":
        return f"{major}.{minor + 1}.0"
    if bump == "feature":
        return f"{major + 1}.0.0"
    raise ValueError(f"bump must be one of {', '.join(BUMPS)}")


def release_prefix(client: str, version: str) -> str:
    if not keys.is_folder(client) or not is_release_version(version):
        raise ValueError("invalid client or version")
    return f"{client}/{PARENT}/{FOLDER}/{version}/"


# ---------- signature

def sign(key: bytes, data: bytes) -> str:
    return qp.sign(key, DOMAIN + data)


def verify(key: bytes, data: bytes, signature: str) -> bool:
    return qp.verify(key, DOMAIN + data, signature)


# ---------- manifest

def _is_sha(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


def is_safe_relpath(rel: object) -> bool:
    """A bundle-relative POSIX path of plain parts (letters, digits, '_', '.', '-'; no '.', '..', drive, backslash)."""
    return isinstance(rel, str) and bool(rel) and all(_PART.fullmatch(p) and p not in (".", "..") for p in rel.split("/"))


def _files(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or not 0 < len(raw) <= MAX_FILES or not {ENTRY_POINT, REQUIREMENTS} <= raw.keys():
        raise ReleaseError("RELEASE_INVALID")
    if not all(is_safe_relpath(rel) and _is_sha(sha) for rel, sha in raw.items()):
        raise ReleaseError("RELEASE_INVALID")
    return dict(raw)


def parse_release(data: bytes) -> Release:
    try:
        raw = json.loads(data)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ReleaseError("RELEASE_INVALID") from None
    if not isinstance(raw, dict) or set(raw) != _DOC_KEYS or raw["format"] != FORMAT or raw["kind"] != KIND:
        raise ReleaseError("RELEASE_INVALID")
    ok = (is_release_version(raw["version"]) and raw["agent_version"] == raw["version"] and _is_sha(raw["zip_sha256"])
          and type(raw["zip_bytes"]) is int and 0 < raw["zip_bytes"] <= MAX_ZIP_BYTES and _is_sha(raw["requirements_sha256"])
          and isinstance(raw["created_at"], str))
    if not ok:
        raise ReleaseError("RELEASE_INVALID")
    files = _files(raw["files"])
    if files[REQUIREMENTS] != raw["requirements_sha256"]:
        raise ReleaseError("RELEASE_INVALID")
    return Release(raw["version"], raw["agent_version"], raw["zip_sha256"], raw["zip_bytes"], raw["requirements_sha256"],
                   files, raw["created_at"])


def member_path(name: str) -> str:
    """The bundle-relative path of a zip member named oregon_sync_agent/<rel>; anything else (absolute, '..', drive,
    backslash, odd characters, another top folder) -> ReleaseError("RELEASE_UNSAFE_PATH")."""
    top, sep, rel = name.partition("/") if isinstance(name, str) else ("", "", "")
    if top != ZIP_ROOT or not sep or not is_safe_relpath(rel):
        raise ReleaseError("RELEASE_UNSAFE_PATH")
    return rel
