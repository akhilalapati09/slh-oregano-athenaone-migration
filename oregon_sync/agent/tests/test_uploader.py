"""Unit tests for oregon_sync/agent/uploader.py. Synthetic data only; AWS calls are stubbed, nothing touches the network.
   py -m pytest oregon_sync/agent -q"""
from __future__ import annotations

import base64
import hashlib

import boto3
import pytest
from botocore.exceptions import ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError
from botocore.stub import ANY, Stubber

from oregon_sync.agent.uploader import UploadError, Uploader, sha256_file

BUCKET = "bkt"
KEY = "run1/c1/part1.csv"


@pytest.fixture
def s3():
    return boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")


@pytest.fixture
def payload(tmp_path):
    path = tmp_path / "part1.csv"
    path.write_bytes(b"id,n\n1,2\n" * 50)
    return path


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _Raises:
    """Client double whose put_object fails with the given exception."""

    def __init__(self, exc: Exception):
        self.exc = exc

    def put_object(self, **_kw):
        raise self.exc


class _Recorder:
    def __init__(self):
        self.calls: list[tuple[str, tuple, dict]] = []

    def put_object(self, **kw):
        self.calls.append(("put_object", (), kw))

    def upload_file(self, *args, **kw):
        self.calls.append(("upload_file", args, kw))


def test_sha256_file_returns_digest_and_size_across_chunks(tmp_path):
    path = tmp_path / "f.bin"
    path.write_bytes(b"abcdefghij" * 7)
    assert sha256_file(path, chunk=4) == (hashlib.sha256(b"abcdefghij" * 7).hexdigest(), 70)


def test_sha256_file_empty_file(tmp_path):
    path = tmp_path / "e.bin"
    path.write_bytes(b"")
    assert sha256_file(path) == (hashlib.sha256(b"").hexdigest(), 0)


def test_put_sends_base64_sha256(s3, payload):
    sha = _sha(payload)
    expected = {
        "Bucket": BUCKET, "Key": KEY, "Body": ANY, "ChecksumSHA256": base64.b64encode(bytes.fromhex(sha)).decode(),
        "Metadata": {"sha256": sha},
    }
    with Stubber(s3) as stub:
        stub.add_response("put_object", {}, expected)
        Uploader(s3, BUCKET).put(payload, KEY, sha)
        stub.assert_no_pending_responses()


def test_bad_digest_permanent(s3, payload):
    with Stubber(s3) as stub:
        stub.add_client_error("put_object", "BadDigest", http_status_code=400)
        with pytest.raises(UploadError) as exc:
            Uploader(s3, BUCKET).put(payload, KEY, _sha(payload))
    assert exc.value.transient is False and exc.value.code == "BadDigest" and str(exc.value) == "BadDigest"
    assert exc.value.__cause__ is not None


def test_slowdown_transient(s3, payload):
    with Stubber(s3) as stub:
        stub.add_client_error("put_object", "SlowDown", http_status_code=503)
        with pytest.raises(UploadError) as exc:
            Uploader(s3, BUCKET).put(payload, KEY, _sha(payload))
    assert exc.value.transient is True and exc.value.code == "SlowDown"


@pytest.mark.parametrize(
    "code, transient",
    [("RequestTimeout", True), ("InternalError", True), ("ServiceUnavailable", True), ("ExpiredToken", True),
     ("AccessDenied", False), ("NoSuchBucket", False)],
)
def test_error_code_classification(s3, payload, code, transient):
    with Stubber(s3) as stub:
        stub.add_client_error("put_object", code, http_status_code=400)
        with pytest.raises(UploadError) as exc:
            Uploader(s3, BUCKET).put(payload, KEY, _sha(payload))
    assert exc.value.transient is transient


@pytest.mark.parametrize(
    "error",
    [EndpointConnectionError(endpoint_url="https://x"), ConnectTimeoutError(endpoint_url="https://x"),
     ReadTimeoutError(endpoint_url="https://x"), ConnectionResetError(), TimeoutError()],
)
def test_connection_and_timeout_errors_are_transient(payload, error):
    with pytest.raises(UploadError) as exc:
        Uploader(_Raises(error), BUCKET).put(payload, KEY, _sha(payload))
    assert exc.value.transient is True and exc.value.code == type(error).__name__ and exc.value.__cause__ is error


def test_large_object_uses_upload_file_with_crc64nvme(payload):
    client = _Recorder()
    sha = _sha(payload)
    Uploader(client, BUCKET, multipart_over=10).put(payload, KEY, sha)
    extra = {"ChecksumAlgorithm": "CRC64NVME", "Metadata": {"sha256": sha}}
    assert client.calls == [("upload_file", (str(payload), BUCKET, KEY), {"ExtraArgs": extra})]


def test_object_at_the_limit_uses_put_object(payload):
    client = _Recorder()
    Uploader(client, BUCKET, multipart_over=payload.stat().st_size).put(payload, KEY, _sha(payload))
    assert [c[0] for c in client.calls] == ["put_object"]
