"""Checks that an artifact the agent reported is really in S3 with the reported size and SHA-256. The boto3 S3 client is
injected (built elsewhere with timeouts and retries); this module never builds one.

    verify_artifact(s3, "bucket", Artifact("acme/sync/r1/batches/B0001/pm/patient.csv.gz", sha_hex, 120, 3))  # "verified"
Returns verified | missing | mismatch; any S3 error other than not-found propagates (the caller decides about retries)."""
from __future__ import annotations

import base64
import binascii
from typing import Any

from botocore.exceptions import ClientError

from oregon_sync.common.protocol import Artifact

_NOT_FOUND = frozenset({"404", "NoSuchKey", "NotFound"})


def _server_sha256(head: dict[str, Any]) -> str | None:
    """Hex of S3's own full-object SHA-256, or None when it has no usable one (a multipart upload's checksum is composite:
    "<b64>-<n>"; a malformed value is treated the same, so it can never raise and be retried forever)."""
    checksum = head.get("ChecksumSHA256")
    if not checksum or "-" in checksum or head.get("ChecksumType") == "COMPOSITE":
        return None
    try:
        return base64.b64decode(checksum, validate=True).hex()
    except binascii.Error:
        return None


def verify_artifact(s3: Any, bucket: str, a: Artifact, check_size: bool = True) -> str:
    """verified when the object exists with a.size bytes and a.sha256. The SHA-256 is S3's full-object checksum when present
    (the uploader's put_object path: checked by S3 on upload). Otherwise it is Metadata["sha256"] (the multipart path, whose
    checksum is CRC64NVME): that value is what the uploader asserted, not something S3 verified. Neither present -> mismatch.
    check_size=False: the reporter did not record the size (encounter PDFs of note runs) - the SHA-256 alone decides."""
    try:
        head = s3.head_object(Bucket=bucket, Key=a.s3_key, ChecksumMode="ENABLED")
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in _NOT_FOUND:
            return "missing"
        raise
    if check_size and head.get("ContentLength") != a.size:
        return "mismatch"
    sha = _server_sha256(head) or head.get("Metadata", {}).get("sha256")
    return "verified" if sha is not None and sha.lower() == a.sha256.lower() else "mismatch"
