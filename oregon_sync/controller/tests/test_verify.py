"""Unit tests for oregon_sync/controller/verify.py. S3 is stubbed with botocore.stub.Stubber; synthetic keys and hashes only.
   py -m pytest oregon_sync/controller -q"""
from __future__ import annotations

import base64
import hashlib

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from oregon_sync.common.protocol import Artifact
from oregon_sync.controller.verify import verify_artifact

BUCKET = "b-sync"
SHA = hashlib.sha256(b"synthetic").hexdigest()
OTHER = hashlib.sha256(b"other").hexdigest()
ART = Artifact("acme/sync/r1/batches/B0001/pm/patient.csv.gz", SHA, 120, 3)
EXPECTED = {"Bucket": BUCKET, "Key": ART.s3_key, "ChecksumMode": "ENABLED"}


def b64(hex_digest):
    return base64.b64encode(bytes.fromhex(hex_digest)).decode("ascii")


@pytest.fixture
def s3():
    return boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")


@pytest.fixture
def stub(s3):
    with Stubber(s3) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def test_verified_via_server_checksum(s3, stub):
    stub.add_response("head_object", {"ContentLength": 120, "ChecksumSHA256": b64(SHA), "Metadata": {"sha256": OTHER}},
                      EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "verified"  # the server-verified checksum wins over the asserted metadata


def test_verified_via_metadata_for_multipart(s3, stub):
    stub.add_response("head_object", {"ContentLength": 120, "ChecksumCRC64NVME": "AAAAAAAAAAA=", "Metadata": {"sha256": SHA}},
                      EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "verified"


def test_composite_sha256_falls_back_to_metadata(s3, stub):
    stub.add_response("head_object", {"ContentLength": 120, "ChecksumSHA256": b64(OTHER) + "-3", "Metadata": {"sha256": SHA}},
                      EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "verified"


def test_size_mismatch(s3, stub):
    stub.add_response("head_object", {"ContentLength": 121, "ChecksumSHA256": b64(SHA)}, EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "mismatch"


def test_sha_mismatch(s3, stub):
    stub.add_response("head_object", {"ContentLength": 120, "ChecksumSHA256": b64(OTHER), "Metadata": {"sha256": SHA}},
                      EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "mismatch"


def test_no_checksum_at_all_is_mismatch(s3, stub):
    stub.add_response("head_object", {"ContentLength": 120, "Metadata": {}}, EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "mismatch"


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
def test_missing(s3, stub, code):
    stub.add_client_error("head_object", code, http_status_code=404, expected_params=EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "missing"


def test_other_error_propagates(s3, stub):
    stub.add_client_error("head_object", "403", http_status_code=403, expected_params=EXPECTED)
    with pytest.raises(ClientError):
        verify_artifact(s3, BUCKET, ART)


def test_malformed_server_checksum_falls_back_to_metadata(s3, stub):
    stub.add_response("head_object", {"ContentLength": 120, "ChecksumSHA256": "not*base64", "Metadata": {"sha256": SHA}},
                      EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "verified"


def test_malformed_server_checksum_without_metadata_is_mismatch(s3, stub):
    stub.add_response("head_object", {"ContentLength": 120, "ChecksumSHA256": "abc"}, EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "mismatch"


def test_sha256_hex_compared_case_insensitively(s3, stub):
    stub.add_response("head_object", {"ContentLength": 120, "Metadata": {"sha256": SHA.upper()}}, EXPECTED)
    assert verify_artifact(s3, BUCKET, ART) == "verified"
