"""Checks one attached document file (an ML.EXTREFERENCES MONIKER from EHR_S11) against the allowed file shares and athena's
Documents import limits, and copies the file to a local work file to be uploaded. No conversion: a file athena does not
accept is reported with a reason code, never changed - and still copied (shipped to S3 as it is) when the only problem is
one of athena's limits (ATHENA_LIMITS: format, size, pages), so the client's every document is in S3 (user 2026-12-03).

    path, reason = locate(moniker, roots)                  # rules 1-2, string rules only - the filesystem is not touched
    path, reason = resolve(moniker, roots)                 # rules 1-3
    check = check_file(moniker, roots, work / "f000001")   # FileCheck(path=<local copy> or None, size, pages, reason)

Rules, first failing rule wins (protocol.REASONS codes):
  1. blank, web address (scheme://), device path (\\\\?\\, \\\\.\\), drive or relative path not under a root
     -> FILE_REF_NOT_SUPPORTED
  2. '..' component, ':' inside the path, or not under one of `roots` once normalised ('/' -> '\\', case-insensitive)
     -> PATH_OUTSIDE_ROOT; such a file is never opened
  3. extension not in ACCEPTED -> UNSUPPORTED_FORMAT (copied, not page-counted)
  4. not a file -> FILE_MISSING; size 0 -> FILE_EMPTY; cannot be opened -> FILE_LOCKED; size > SHIP_MAX_BYTES ->
     OVER_SIZE_LIMIT, not copied; size > MAX_BYTES -> OVER_SIZE_LIMIT (copied)
  5. copied to the work file with a size guard (OVER_SIZE_LIMIT, not copied, if it grows past SHIP_MAX_BYTES) and a per-file
     time limit (FILE_READ_TIMEOUT; FILE_TIMEOUT_S per 50 MB, checked between 1 MB reads: a single stalled network read is
     bounded by the Windows SMB session timeout)
  6. pages, on the local copy: PDF by pypdf (an encrypted PDF is read only when it opens without a password), TIFF / GIF
     frames by Pillow, BMP / PNG / JPG = 1. Any parse error -> PAGE_COUNT_UNREADABLE; > MAX_PAGES -> OVER_PAGE_LIMIT.
FileCheck.path is set (a local copy the caller uploads and deletes) when reason is None or in ATHENA_LIMITS; every other
reason leaves no local copy. Roots are UNC share roots in production (\\\\server\\share) and local folders in tests.
Nothing here logs; reasons are codes only - never the reference, which holds folder and file names (PHI)."""
from __future__ import annotations

import logging
import ntpath
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

ACCEPTED = (".pdf", ".tif", ".tiff", ".bmp", ".png", ".jpg", ".jpeg", ".gif")
ATHENA_MAX_BYTES = 50 * 1024 * 1024
MAX_BYTES = ATHENA_MAX_BYTES
DEFAULT_SHIP_MAX_BYTES = 200 * 1024 * 1024     # larger than athena's limit but still shipped; above this: not copied at all
SHIP_MAX_BYTES = DEFAULT_SHIP_MAX_BYTES
ATHENA_LIMITS = frozenset({"UNSUPPORTED_FORMAT", "OVER_SIZE_LIMIT", "OVER_PAGE_LIMIT", "PAGE_COUNT_UNREADABLE"})
MAX_PAGES = 175
FILE_TIMEOUT_S = 300                  # per file: 50 MB at ~1.4 Mbit/s still fits
CHUNK = 1 << 20
SINGLE_PAGE = (".bmp", ".png", ".jpg", ".jpeg")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")

logging.getLogger("pypdf").setLevel(logging.ERROR)    # its warnings can quote document metadata


@dataclass(frozen=True)
class FileCheck:
    path: Path | None           # the local copy (the caller uploads and deletes it): accepted, or rejected for ATHENA_LIMITS
    size: int | None
    pages: int | None
    reason: str | None          # None = accepted


class RootProbe:
    """Is a share root reachable? Asked only for the roots a batch's files use, answered once per ttl_s (a dead server costs
    one network timeout per ttl_s, not one per batch)."""

    def __init__(self, ttl_s: float = 900, clock: Callable[[], float] = time.monotonic,
                 is_dir: Callable[[str], bool] = lambda root: Path(root).is_dir()):
        self._ttl, self._clock, self._is_dir = ttl_s, clock, is_dir
        self._seen: dict[str, tuple[bool, float]] = {}

    def reachable(self, root: str) -> bool:
        key, now = root.casefold(), self._clock()
        hit = self._seen.get(key)
        if hit is None or now - hit[1] >= self._ttl:
            hit = (bool(self._is_dir(root)), now)
            self._seen[key] = hit
            if not hit[0]:
                log.warning("document_root_unavailable root=%s", root)      # a share path: no patient data
        return hit[0]


def root_of(path: str, roots: Sequence[str]) -> str | None:
    """The configured root a normalised path sits under (longest match), or None."""
    folded = path.casefold()
    under = [r for r in roots if folded.startswith(_norm_root(r) + "\\")]
    return max(under, key=len) if under else None


def _norm_root(root: str) -> str:
    return ntpath.normpath(root.replace("/", "\\")).rstrip("\\").casefold()


def _under(path: str, roots: Sequence[str]) -> bool:
    folded = path.casefold()
    return any(folded.startswith(r + "\\") for r in roots)


def resolve(file_ref: str, roots: Sequence[str]) -> tuple[str | None, str | None]:
    """(normalised path, None) when the reference passes rules 1-3, else (None, reason). Pure: nothing is opened."""
    norm, reason = locate(file_ref, roots)
    if norm is not None and ntpath.splitext(norm)[1].lower() not in ACCEPTED:
        return None, "UNSUPPORTED_FORMAT"
    return norm, reason


def locate(file_ref: str, roots: Sequence[str]) -> tuple[str | None, str | None]:
    """(normalised path, None) when the reference passes rules 1-2 (a file under an allowed share, any format), else
    (None, reason). Pure: nothing is opened."""
    ref = (file_ref or "").strip()
    if not ref or _SCHEME.match(ref):
        return None, "FILE_REF_NOT_SUPPORTED"
    path = ref.replace("/", "\\")
    if path.startswith(("\\\\?\\", "\\\\.\\")):
        return None, "FILE_REF_NOT_SUPPORTED"
    norm_roots = [_norm_root(r) for r in roots]
    unc = path.startswith("\\\\")
    if not unc and not any(path.casefold().startswith(r) for r in norm_roots):
        return None, "FILE_REF_NOT_SUPPORTED"                   # a drive or relative path outside every root
    parts = path.split("\\")
    if ".." in parts or ":" in (path if unc else path[2:]):
        return None, "PATH_OUTSIDE_ROOT"
    norm = ntpath.normpath(path)
    if not _under(norm, norm_roots):
        return None, "PATH_OUTSIDE_ROOT"
    return norm, None


def copy_guarded(src: Path, dst: Path, max_bytes: int, timeout_s: float, chunk: int = CHUNK,
                 clock: Callable[[], float] = time.monotonic) -> str | None:
    """Copy src to dst; None when complete, else a reason (dst removed): OVER_SIZE_LIMIT when more than max_bytes are read,
    FILE_READ_TIMEOUT past timeout_s, FILE_LOCKED when src cannot be read."""
    deadline = clock() + timeout_s
    reason = None
    try:
        with src.open("rb") as fin, dst.open("wb") as fout:
            copied = 0
            while block := fin.read(chunk):
                copied += len(block)
                if copied > max_bytes:
                    reason = "OVER_SIZE_LIMIT"
                    break
                if clock() > deadline:
                    reason = "FILE_READ_TIMEOUT"
                    break
                fout.write(block)
    except FileNotFoundError:
        reason = "FILE_MISSING"
    except OSError:              # PermissionError: locked by another program; a dropped share connection
        reason = "FILE_LOCKED"
    if reason:
        dst.unlink(missing_ok=True)
    return reason


IMAGE_SIGNATURES = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"),
                    (b"II*\x00", "tif"), (b"MM\x00*", "tif"), (b"%PDF-", "pdf"), (b"BM", "bmp"))


def image_extension(data: bytes) -> str | None:
    """The file type of stored bytes from their first bytes (images held inside the EHR database have no file name):
    'png' / 'jpg' / 'gif' / 'tif' / 'pdf' / 'bmp', None when the bytes are none of those (shipped as .bin, unconverted)."""
    return next((ext for magic, ext in IMAGE_SIGNATURES if data.startswith(magic)), None)


class PageCountError(Exception):
    """The page count of a file cannot be read."""


def count_pages(path: Path, suffix: str) -> int:
    suffix = suffix.lower()
    if suffix in SINGLE_PAGE:
        return 1
    try:
        if suffix == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            if reader.is_encrypted and not reader.decrypt(""):
                raise PageCountError("encrypted")
            return len(reader.pages)
        from PIL import Image
        with Image.open(path) as image:
            return int(getattr(image, "n_frames", 1))
    except PageCountError:
        raise
    except Exception as exc:  # any parser failure means the pages cannot be counted
        raise PageCountError(type(exc).__name__) from exc


def check_file(file_ref: str, roots: Sequence[str], copy_to: Path, timeout_s: float = FILE_TIMEOUT_S) -> FileCheck:
    """All rules for one reference; the file is copied to copy_to (same suffix appended) when it is accepted or rejected only
    for athena's limits (ATHENA_LIMITS) - see the module rules."""
    norm, reason = locate(file_ref, roots)
    if norm is None:
        return FileCheck(None, None, None, reason)
    src = Path(norm)
    try:
        if not src.is_file():
            return FileCheck(None, None, None, "FILE_MISSING")
        size = src.stat().st_size
    except OSError:
        return FileCheck(None, None, None, "FILE_LOCKED")
    if size == 0:
        return FileCheck(None, None, None, "FILE_EMPTY")
    if size > SHIP_MAX_BYTES:
        return FileCheck(None, size, None, "OVER_SIZE_LIMIT")
    suffix = ntpath.splitext(norm)[1].lower()
    local = copy_to.with_name(copy_to.name + suffix)
    reason = copy_guarded(src, local, SHIP_MAX_BYTES, timeout_s * max(1, -(-size // ATHENA_MAX_BYTES)))
    if reason:
        return FileCheck(None, None, None, reason)
    size = local.stat().st_size
    if suffix not in ACCEPTED:
        return FileCheck(local, size, None, "UNSUPPORTED_FORMAT")
    try:
        pages: int | None = count_pages(local, suffix)
    except PageCountError:
        pages, reason = None, "PAGE_COUNT_UNREADABLE"
    if reason is None and size > MAX_BYTES:
        reason = "OVER_SIZE_LIMIT"
    elif reason is None and pages is not None and pages > MAX_PAGES:
        reason = "OVER_PAGE_LIMIT"
    return FileCheck(local, size, pages, reason)
