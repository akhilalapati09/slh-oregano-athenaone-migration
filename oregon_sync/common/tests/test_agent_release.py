"""Unit tests for oregon_sync/common/agent_release.py: semantic versions (shape, order, bump), domain-separated signature, release manifest rules and
safe zip member paths. Synthetic values only.
   py -m pytest oregon_sync/common/tests/test_agent_release.py -q"""
from __future__ import annotations

import pytest

from oregon_sync.common import agent_release as ar
from oregon_sync.common import query_pack as qp

KEY = bytes(range(32))
SHA = "ab" * 32


def _manifest(**over) -> dict:
    files = {"requirements.txt": SHA, "oregon_sync/agent/main.py": "cd" * 32}
    doc = {"format": ar.FORMAT, "kind": ar.KIND, "version": "2.0.1", "agent_version": "2.0.1", "zip_sha256": "ef" * 32,
           "zip_bytes": 1234, "requirements_sha256": SHA, "files": files, "created_at": "2026-12-02T10:00:00Z"}
    doc.update(over)
    return doc


# ---------- versions (semantic: MAJOR.MINOR.PATCH)
@pytest.mark.parametrize("value, ok", [("2.0.0", True), ("2.10.31", True), ("0.0.1", True), ("10.0.0", True),
                                       ("2.0", False), ("2.0.0.1", False), ("02.0.0", False), ("2.01.0", False),
                                       ("2.0.0-rc1", False), ("v2.0.0", False), ("20261202.1", False), ("1", False),
                                       ("../2.0.0", False), (2.0, False), (None, False)])
def test_release_version_is_semver(value, ok):
    assert ar.is_release_version(value) is ok


@pytest.mark.parametrize("candidate, running, newer", [
    ("2.0.1", "2.0.0", True), ("2.10.0", "2.9.3", True), ("2.0.10", "2.0.9", True),   # numeric, not text order
    ("3.0.0", "2.99.99", True), ("2.1.0", "2.0.7", True),
    ("2.0.0", "2.0.0", False), ("2.0.0", "2.0.1", False), ("1.9.9", "2.0.0", False),
])
def test_is_newer_compares_numerically(candidate, running, newer):
    assert ar.is_newer(candidate, running) is newer


def test_version_key_orders_numerically():
    assert sorted(["2.10.0", "2.9.3", "10.0.0", "2.9.10"], key=ar.version_key) == ["2.9.3", "2.9.10", "2.10.0", "10.0.0"]


@pytest.mark.parametrize("current, bump, expected", [
    ("2.0.0", "fix", "2.0.1"), ("2.3.9", "fix", "2.3.10"),
    ("2.0.7", "enhancement", "2.1.0"), ("2.9.3", "enhancement", "2.10.0"),
    ("2.4.6", "feature", "3.0.0"), ("9.9.9", "feature", "10.0.0"),
])
def test_next_version_per_bump_level(current, bump, expected):
    assert ar.next_version(current, bump) == expected


@pytest.mark.parametrize("current, bump", [("2.0.0", "major"), ("2.0.0", ""), ("2.0", "fix"), ("20261202.1", "fix")])
def test_next_version_refuses_an_unknown_level_or_a_malformed_version(current, bump):
    with pytest.raises(ValueError):
        ar.next_version(current, bump)


def test_release_prefix_sits_under_query_packs():
    assert ar.release_prefix("migration/Oregon", "2.0.1") == "migration/Oregon/query-packs/agent-releases/2.0.1/"
    for client, version in (("../x", "2.0.1"), ("migration/Oregon", "../x"), ("migration/Oregon", "20261202.1")):
        with pytest.raises(ValueError):
            ar.release_prefix(client, version)


def test_the_release_folder_and_versions_never_pass_as_a_query_pack():
    """Releases live under <client>/query-packs/agent-releases/ (no IAM change): no pack id can address that folder."""
    assert ar.FOLDER == "agent-releases" and not qp.is_pack_version(ar.FOLDER)
    assert not any(qp.is_pack_version(v) for v in ("2.0.0", "2.0.1", "10.20.30"))
    assert not any(ar.is_release_version(v) for v in ("20261202.1", "20261202.12"))


# ---------- signature: domain separated from query packs
def test_sign_and_verify_roundtrip_and_tamper():
    data = ar.manifest_bytes(_manifest())
    sig = ar.sign(KEY, data)
    assert ar.verify(KEY, data, sig)
    assert not ar.verify(KEY, data + b" ", sig)
    assert not ar.verify(bytes(32), data, sig)
    assert not ar.verify(KEY, data, "not-hex")


def test_a_query_pack_signature_never_validates_as_a_release_and_vice_versa():
    data = ar.manifest_bytes(_manifest())
    assert not ar.verify(KEY, data, qp.sign(KEY, data))          # pack signature over the same bytes: refused
    assert not qp.verify(KEY, data, ar.sign(KEY, data))          # release signature is not a pack signature either
    assert ar.sign(KEY, data) == qp.sign(KEY, ar.DOMAIN + data)


def test_wrong_sized_key_is_refused():
    with pytest.raises(qp.PackError):
        ar.sign(b"short", b"x")


# ---------- manifest
def test_parse_release_reads_a_valid_manifest():
    rel = ar.parse_release(ar.manifest_bytes(_manifest()))
    assert rel.version == "2.0.1" and rel.zip_bytes == 1234 and rel.requirements_sha256 == SHA
    assert rel.files["oregon_sync/agent/main.py"] == "cd" * 32 and rel.agent_version == "2.0.1"


@pytest.mark.parametrize("over", [
    {"format": 2}, {"kind": "query-pack"}, {"version": "x"}, {"version": "20261202.1"}, {"agent_version": True},
    {"agent_version": 2}, {"agent_version": "2.0.0"}, {"zip_sha256": "AB" * 32},     # agent_version == version
    {"zip_bytes": 0}, {"zip_bytes": ar.MAX_ZIP_BYTES + 1}, {"requirements_sha256": "cd" * 32},   # must match the file
    {"files": {}}, {"files": {"requirements.txt": SHA}},                                         # no agent entry point
    {"files": {"requirements.txt": SHA, "oregon_sync/agent/main.py": SHA, "../evil.py": SHA}},
    {"files": {"requirements.txt": SHA, "oregon_sync/agent/main.py": "zz"}}, {"created_at": 5}, {"extra": 1},
])
def test_parse_release_refuses_anything_off(over):
    with pytest.raises(ar.ReleaseError) as err:
        ar.parse_release(ar.manifest_bytes(_manifest(**over)))
    assert err.value.code == "RELEASE_INVALID"


def test_parse_release_refuses_bad_json_and_a_query_pack_manifest():
    for data in (b"{", b"[]", qp.manifest_bytes({"format": 1, "pack": "20261202.1", "created_at": "t", "queries": []})):
        with pytest.raises(ar.ReleaseError):
            ar.parse_release(data)


# ---------- zip member paths
@pytest.mark.parametrize("name, rel", [
    ("oregon_sync_agent/README.md", "README.md"), ("oregon_sync_agent/oregon_sync/agent/main.py", "oregon_sync/agent/main.py"),
    ("oregon_sync_agent/1_set_secrets.cmd", "1_set_secrets.cmd"),
])
def test_member_path_strips_the_bundle_folder(name, rel):
    assert ar.member_path(name) == rel


@pytest.mark.parametrize("name", [
    "README.md", "oregon_sync_agent/../evil.py", "oregon_sync_agent/a/../../evil.py", "/oregon_sync_agent/x.py",
    "oregon_sync_agent/C:/x.py", "oregon_sync_agent\\..\\evil.py", "oregon_sync_agent/a\\b.py", "oregon_sync_agent/",
    "oregon_sync_agent//x.py", "oregon_sync_agent/./x.py", "oregon_sync_agent/x y.py", "../oregon_sync_agent/x.py",
])
def test_member_path_refuses_unsafe_names(name):
    with pytest.raises(ar.ReleaseError) as err:
        ar.member_path(name)
    assert err.value.code == "RELEASE_UNSAFE_PATH"
