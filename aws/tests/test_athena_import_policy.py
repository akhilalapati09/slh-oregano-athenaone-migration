"""Structural tests for aws/athena-import-read-policy.json: the IAM user policy whose access key athena's import team uses to
read our migrated documents (Document Link = s3://<bucket>/migration/Oregon/sync/documents/...). Read-only, documents only.
   py -m pytest aws/tests/test_athena_import_policy.py -q"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

POLICY = Path(__file__).resolve().parents[1] / "athena-import-read-policy.json"
BUCKETS = ("slh-rpa-intg", "slh-rpa")
DOCS = "migration/Oregon/sync/documents/"


@pytest.fixture(scope="module")
def doc():
    return json.loads(POLICY.read_text(encoding="utf-8"))


def _actions(stmt) -> list[str]:
    a = stmt["Action"]
    return [a] if isinstance(a, str) else a


def _resources(stmt) -> list[str]:
    r = stmt["Resource"]
    return [r] if isinstance(r, str) else r


def test_valid_policy_document(doc):
    assert doc["Version"] == "2012-10-17" and doc["Statement"]
    assert all(s.get("Sid") for s in doc["Statement"])


def test_allows_only_get_and_list(doc):
    allowed = {a for s in doc["Statement"] if s["Effect"] == "Allow" for a in _actions(s)}
    assert allowed == {"s3:GetObject", "s3:ListBucket"}
    assert not any("*" in a for s in doc["Statement"] if s["Effect"] == "Allow" for a in _actions(s))


def test_no_write_or_delete_anywhere(doc):
    for s in doc["Statement"]:
        if s["Effect"] == "Allow":
            assert not any(word in a for a in _actions(s) for word in ("Put", "Delete", "Abort", "Restore", "Acl"))


def test_objects_only_under_documents(doc):
    (get,) = [s for s in doc["Statement"] if s["Effect"] == "Allow" and "s3:GetObject" in _actions(s)]
    assert sorted(_resources(get)) == sorted(f"arn:aws:s3:::{b}/{DOCS}*" for b in BUCKETS)


def test_list_only_the_documents_prefix(doc):
    (lst,) = [s for s in doc["Statement"] if s["Effect"] == "Allow" and "s3:ListBucket" in _actions(s)]
    assert sorted(_resources(lst)) == sorted(f"arn:aws:s3:::{b}" for b in BUCKETS)
    assert lst["Condition"] == {"StringLike": {"s3:prefix": [f"{DOCS}*"]}}


def test_insecure_transport_denied(doc):
    deny = [s for s in doc["Statement"] if s["Effect"] == "Deny"]
    assert deny and deny[0]["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    assert _actions(deny[0]) == ["s3:*"]
