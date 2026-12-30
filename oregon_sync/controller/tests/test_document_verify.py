"""Unit tests for oregon_sync/controller/document_verify.py: every uploaded document checked in S3 by size and SHA-256, each
distinct key once, in parallel. S3 is a small thread-safe fake; synthetic keys and hashes only.
   py -m pytest oregon_sync/controller/tests/test_document_verify.py -q"""
from __future__ import annotations

import base64
import hashlib
import threading

import pytest
from botocore.exceptions import ClientError

from oregon_sync.controller.document_verify import DocRef, verify_documents

BUCKET = "b-sync"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _key(sha: str) -> str:
    return f"migration/Oregon/sync/documents/{sha[:2]}/{sha}.pdf"


class FakeS3:
    """head_object answers from {key: (size, sha_hex, composite)}; records every call; can raise a chosen error code."""

    def __init__(self, objects: dict[str, tuple[int, str, bool]], error: str | None = None):
        self.objects, self.error, self.calls = objects, error, []
        self._lock = threading.Lock()

    def head_object(self, Bucket: str, Key: str, ChecksumMode: str) -> dict:
        with self._lock:
            self.calls.append((Bucket, Key, ChecksumMode))
        if self.error:
            raise ClientError({"Error": {"Code": self.error}}, "HeadObject")
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        size, sha, composite = self.objects[Key]
        checksum = base64.b64encode(bytes.fromhex(sha)).decode() + ("-3" if composite else "")
        return {"ContentLength": size, "ChecksumSHA256": checksum, "Metadata": {"sha256": sha}}


A, B = _sha(b"a"), _sha(b"b")


def test_verified():
    s3 = FakeS3({_key(A): (10, A, False)})
    assert verify_documents(s3, BUCKET, [DocRef(_key(A), A, 10)]) == {_key(A): "verified"}
    assert s3.calls == [(BUCKET, _key(A), "ENABLED")]


def test_composite_checksum_falls_back_to_metadata():
    s3 = FakeS3({_key(A): (10, A, True)})
    assert verify_documents(s3, BUCKET, [DocRef(_key(A), A, 10)]) == {_key(A): "verified"}


def test_missing_404():
    assert verify_documents(FakeS3({}), BUCKET, [DocRef(_key(A), A, 10)]) == {_key(A): "missing"}


def test_size_mismatch():
    s3 = FakeS3({_key(A): (11, A, False)})
    assert verify_documents(s3, BUCKET, [DocRef(_key(A), A, 10)]) == {_key(A): "mismatch"}


def test_sha_mismatch():
    s3 = FakeS3({_key(A): (10, B, False)})
    assert verify_documents(s3, BUCKET, [DocRef(_key(A), A, 10)]) == {_key(A): "mismatch"}


def test_duplicate_keys_checked_once():
    s3 = FakeS3({_key(A): (10, A, False), _key(B): (5, B, False)})
    refs = [DocRef(_key(A), A, 10), DocRef(_key(B), B, 5), DocRef(_key(A), A, 10)]
    assert verify_documents(s3, BUCKET, refs, workers=4) == {_key(A): "verified", _key(B): "verified"}
    assert sorted(k for _, k, _ in s3.calls) == sorted([_key(A), _key(B)])


def test_many_keys_in_parallel():
    objects = {_key(_sha(str(i).encode())): (i + 1, _sha(str(i).encode()), False) for i in range(200)}
    refs = [DocRef(k, sha, size) for k, (size, sha, _) in objects.items()]
    result = verify_documents(FakeS3(objects), BUCKET, refs, workers=16)
    assert len(result) == 200 and set(result.values()) == {"verified"}


def test_other_s3_error_propagates():
    with pytest.raises(ClientError):
        verify_documents(FakeS3({}, error="AccessDenied"), BUCKET, [DocRef(_key(A), A, 10)])


def test_workers_must_be_positive():
    with pytest.raises(ValueError):
        verify_documents(FakeS3({}), BUCKET, [], workers=0)


def test_unknown_size_is_checked_by_sha256_only():
    s3 = FakeS3({_key(A): (10, A, False), _key(B): (10, A, False)})     # B's object holds A's bytes
    assert verify_documents(s3, BUCKET, [DocRef(_key(A), A, None), DocRef(_key(B), B, None)]) == {
        _key(A): "verified", _key(B): "mismatch"}
