"""Fetches a signed query pack from S3 for the run_report handler, verifies it, and caches it on the client machine.

    store = PackStore(s3, bucket, "migration/Oregon", state_dir / "query-packs", key)   # key: 32 bytes (QUERY_PACK_KEY)
    sql, query = store.query("20261127.1", "Q5")       # checked SQL text + its manifest entry

Order: manifest.json + manifest.sig are downloaded and the HMAC verified BEFORE any SQL file is fetched; then each file's
SHA-256 must match the manifest and its text must pass query_pack.check_read_only. The cache (<cache_dir>/<pack>/) is
verified again on every call (signature, hash, read-only check) and dropped on any mismatch, so the next call downloads
again. A download goes to <pack>.part and is renamed when complete. Errors: query_pack.PackError(code) for permanent faults
(PACK_NOT_FOUND, PACK_SIGNATURE_INVALID, PACK_INVALID, PACK_FILE_CHANGED, REPORT_NOT_IN_PACK, QUERY_NOT_READ_ONLY, BAD_PARAMS);
PackUnavailable for transient S3 / network faults (the command is retried later). Nothing logs SQL text."""
from __future__ import annotations

import hashlib
import logging
import shutil
from pathlib import Path
from typing import Any

from botocore import exceptions as bexc

from oregon_sync.agent.uploader import is_transient
from oregon_sync.common import keys
from oregon_sync.common import query_pack as qp

MAX_OBJECT_BYTES = 1 << 20          # a manifest or one query: far below 1 MB
log = logging.getLogger(__name__)


class PackUnavailable(RuntimeError):
    """A transient S3 / network fault while fetching a pack; the class name of the cause is the message."""


class PackStore:
    def __init__(self, s3: Any, bucket: str, client: str, cache_dir: Path, key: bytes):
        qp.sign(key, b"")                        # PackError(PACK_KEY_INVALID) for a wrong-sized key
        if not keys.is_folder(client):
            raise ValueError("invalid client")
        self._s3, self._bucket, self._client, self._cache, self._key = s3, bucket, client, cache_dir, key

    def query(self, pack: str, report: str) -> tuple[str, qp.Query]:
        if not qp.is_pack_version(pack) or not qp.is_report_id(report):
            raise qp.PackError("BAD_PARAMS")
        folder = self._cache / pack
        if not (folder / qp.MANIFEST).is_file():
            self._download(pack, folder)
        try:
            return self._checked(pack, report, folder)
        except qp.PackError as exc:
            if exc.code != "REPORT_NOT_IN_PACK":
                shutil.rmtree(folder, ignore_errors=True)
                log.warning("query_pack_dropped pack=%s code=%s", pack, exc.code)
            raise

    # ---------- internals ----------

    def _manifest(self, data: bytes, signature: bytes, pack: str) -> qp.Manifest:
        if not qp.verify(self._key, data, signature.decode("ascii", errors="replace").strip()):
            raise qp.PackError("PACK_SIGNATURE_INVALID")
        manifest = qp.parse_manifest(data)
        if manifest.pack != pack:
            raise qp.PackError("PACK_INVALID")
        return manifest

    def _checked(self, pack: str, report: str, folder: Path) -> tuple[str, qp.Query]:
        manifest = self._manifest((folder / qp.MANIFEST).read_bytes(), (folder / qp.SIGNATURE).read_bytes(), pack)
        query = manifest.query(report)
        path = folder / query.file
        raw = path.read_bytes() if path.is_file() else b""
        if hashlib.sha256(raw).hexdigest() != query.sha256:
            raise qp.PackError("PACK_FILE_CHANGED")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise qp.PackError("PACK_INVALID") from None
        return qp.check_read_only(text), query

    def _get(self, key: str) -> bytes:
        try:
            body = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"]
            data = body.read(MAX_OBJECT_BYTES + 1)
        except bexc.ClientError as exc:
            if is_transient(exc):
                raise PackUnavailable(type(exc).__name__) from exc
            code = str(exc.response.get("Error", {}).get("Code") or "ClientError")
            log.warning("query_pack_get_refused key=%s code=%s", key, code)   # key built from ids only
            raise qp.PackError("PACK_NOT_FOUND") from None
        except Exception as exc:  # connection faults are transient, anything else propagates
            if is_transient(exc):
                raise PackUnavailable(type(exc).__name__) from exc
            raise
        if len(data) > MAX_OBJECT_BYTES:
            raise qp.PackError("PACK_INVALID")
        return data

    def _download(self, pack: str, folder: Path) -> None:
        prefix = f"{self._client}/query-packs/{pack}/"
        part = folder.with_name(folder.name + ".part")
        shutil.rmtree(part, ignore_errors=True)
        try:
            data, signature = self._get(prefix + qp.MANIFEST), self._get(prefix + qp.SIGNATURE)
            manifest = self._manifest(data, signature, pack)      # verified before any SQL is fetched
            part.mkdir(parents=True)
            for query in manifest.queries:
                (part / query.file).write_bytes(self._get(prefix + query.file))
            (part / qp.SIGNATURE).write_bytes(signature)
            (part / qp.MANIFEST).write_bytes(data)                 # written last: its presence marks a complete pack
            shutil.rmtree(folder, ignore_errors=True)
            part.rename(folder)
            log.info("query_pack_cached pack=%s queries=%d", pack, len(manifest.queries))
        finally:
            shutil.rmtree(part, ignore_errors=True)
