"""Checks that every document the agent reported as uploaded (extract_documents metadata parts, status uploaded) is really in
S3 with the reported size and SHA-256. Each distinct key is checked once (documents are content-addressed: a file shared by
two documents is one object), with a bounded thread pool - millions of HEADs must not run one after another. The boto3 S3
client is injected (built elsewhere with timeouts and retries; boto3 clients are thread-safe).

    result = verify_documents(s3, "bucket", [DocRef(s3_key, sha256, size), ...])   # {s3_key: verified | missing | mismatch}
The per-object rule is verify.verify_artifact (S3's full-object SHA-256, else the uploader's Metadata["sha256"]). Any S3
error other than not-found propagates (the caller decides about retries)."""
from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, NamedTuple

from oregon_sync.common.protocol import Artifact
from oregon_sync.controller.verify import verify_artifact

DEFAULT_WORKERS = 16


class DocRef(NamedTuple):
    s3_key: str
    sha256: str
    size: int | None            # None: not recorded (a note run's encounter PDF) - checked by SHA-256 only


def verify_documents(s3: Any, bucket: str, rows: Iterable[DocRef], workers: int = DEFAULT_WORKERS) -> dict[str, str]:
    if workers < 1:
        raise ValueError("workers must be at least 1")
    distinct: dict[str, DocRef] = {}
    for ref in rows:
        distinct.setdefault(ref.s3_key, ref)

    def check(ref: DocRef) -> str:
        return verify_artifact(s3, bucket, Artifact(ref.s3_key, ref.sha256, ref.size or 0, 0), check_size=ref.size is not None)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="verify") as pool:
        return dict(zip(distinct, pool.map(check, distinct.values()), strict=True))
