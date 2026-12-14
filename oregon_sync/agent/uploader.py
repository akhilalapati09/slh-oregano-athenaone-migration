"""Uploads one result file to S3 with a verified SHA-256 and classifies failures as transient (retry later) or permanent.
The boto3 client is injected (built elsewhere with timeouts and standard retries); this module never builds one.

    sha, size = sha256_file(path)
    Uploader(s3, "bucket").put(path, "run1/c1/part1.csv", sha)   # raises UploadError(code, transient)
UploadError carries the error code or exception class name only, with the original exception chained."""
from __future__ import annotations

import base64
import hashlib
import logging
from pathlib import Path
from typing import Any

from boto3.exceptions import S3UploadFailedError
from botocore import exceptions as bexc

log = logging.getLogger(__name__)

TRANSIENT_CODES = frozenset({
    "SlowDown", "RequestTimeout", "InternalError", "ServiceUnavailable", "ExpiredToken", "ExpiredTokenException",
    "RequestExpired", "Throttling", "ThrottlingException", "RequestThrottled",
})
CONNECTION_ERRORS = (ConnectionError, TimeoutError, bexc.ConnectionError, bexc.HTTPClientError)


class UploadError(RuntimeError):
    def __init__(self, code: str, transient: bool):
        super().__init__(code)
        self.code = code
        self.transient = transient


def _code(exc: bexc.ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code") or type(exc).__name__)


def is_transient(exc: BaseException) -> bool:
    """True for faults worth retrying later: connection/timeout errors, transient AWS error codes, UploadError.transient."""
    if isinstance(exc, UploadError):
        return exc.transient
    if isinstance(exc, bexc.ClientError):
        return _code(exc) in TRANSIENT_CODES
    return isinstance(exc, CONNECTION_ERRORS)


def sha256_file(path: Path, chunk: int = 1 << 20) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while block := fh.read(chunk):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


class Uploader:
    def __init__(self, s3: Any, bucket: str, multipart_over: int = 5 * 1024**3):
        self._s3 = s3
        self._bucket = bucket
        self._multipart_over = multipart_over

    def put(self, path: Path, key: str, sha256_hex: str, ref: str = "") -> None:
        """ref: what a refused upload logs instead of the key (ids only) - a document key holds the original file name."""
        try:
            if path.stat().st_size <= self._multipart_over:
                self._put_object(path, key, sha256_hex)
            else:
                self._s3.upload_file(
                    str(path), self._bucket, key,
                    ExtraArgs={"ChecksumAlgorithm": "CRC64NVME", "Metadata": {"sha256": sha256_hex}},
                )
        except bexc.ClientError as exc:
            self._refused(ref or key, _code(exc))
            raise UploadError(_code(exc), is_transient(exc)) from exc
        except S3UploadFailedError as exc:  # upload_file wraps the ClientError; its text holds the local path, never surfaced
            cause = exc.__context__ or exc.__cause__
            if isinstance(cause, bexc.ClientError):
                self._refused(ref or key, _code(cause))
                raise UploadError(_code(cause), is_transient(cause)) from exc
            raise UploadError(type(exc).__name__, False) from exc
        except CONNECTION_ERRORS as exc:
            raise UploadError(type(exc).__name__, True) from exc

    def _refused(self, where: str, code: str) -> None:
        """Where the upload went and what AWS answered: an id-only key (keys.py) or, for a document, its ids - no patient
        data."""
        log.warning("upload_refused bucket=%s key=%s code=%s", self._bucket, where, code)

    def _put_object(self, path: Path, key: str, sha256_hex: str) -> None:
        checksum = base64.b64encode(bytes.fromhex(sha256_hex)).decode("ascii")
        with path.open("rb") as body:
            self._s3.put_object(
                Bucket=self._bucket, Key=key, Body=body, ChecksumSHA256=checksum, Metadata={"sha256": sha256_hex}
            )
