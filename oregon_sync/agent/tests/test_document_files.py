"""Unit tests for oregon_sync/agent/sources/document_files.py: the checks an attached file must pass before it is uploaded
(allowed share, format, size, pages - athena's limits) and the guarded local copy. Synthetic files in tmp_path only; UNC
references are checked as strings and never opened.
   py -m pytest oregon_sync/agent/tests/test_document_files.py -q"""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfWriter

from oregon_sync.agent.sources import document_files as df
from oregon_sync.common.protocol import REASONS

SHARE = r"\\NSCIMS01.NSC.LOCAL\READDOCS$"


def _pdf(path: Path, pages: int, password: str | None = None) -> Path:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    if password:
        writer.encrypt(password)
    with path.open("wb") as fh:
        writer.write(fh)
    return path


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "share"
    root.mkdir(exist_ok=True)
    return root


def _check(tmp_path: Path, ref: str, roots=None) -> df.FileCheck:
    copies = tmp_path / "copies"
    copies.mkdir(exist_ok=True)
    return df.check_file(ref, roots or [str(_root(tmp_path))], copies / "f")


def test_new_reason_codes_are_protocol_reasons():
    for code in ("FILE_REF_NOT_SUPPORTED", "UNSUPPORTED_FORMAT", "OVER_SIZE_LIMIT", "OVER_PAGE_LIMIT",
                 "PAGE_COUNT_UNREADABLE", "FILE_READ_TIMEOUT", "PATH_OUTSIDE_ROOT", "FILE_MISSING", "FILE_EMPTY"):
        assert code in REASONS


# ---------- string rules (no filesystem) ----------

@pytest.mark.parametrize("ref", ["", "   ", "http://scan01/doc.pdf", "https://x.example/a.pdf", "file://server/a.pdf",
                                 r"\\?\C:\docs\a.pdf", r"\\.\pipe\x"])
def test_web_link_or_blank_not_supported(ref):
    assert df.resolve(ref, [SHARE]) == (None, "FILE_REF_NOT_SUPPORTED")


@pytest.mark.parametrize("ref", [r"X:\scans\a.pdf", r"C:\Program Files\Scan\a.pdf", r"scans\a.pdf", "a.pdf"])
def test_drive_path_not_supported(ref):
    assert df.resolve(ref, [SHARE]) == (None, "FILE_REF_NOT_SUPPORTED")


@pytest.mark.parametrize("ref", [SHARE + r"\..\C$\x.pdf", "//NSCIMS01.NSC.LOCAL/READDOCS$/../C$/x.pdf",
                                 SHARE + r"\a\..\..\b.pdf", r"\\NSCIMS01.NSC.LOCAL\READDOCS1$\a.pdf",
                                 r"\\OTHERSERVER\READDOCS$\a.pdf", SHARE + r"\a.pdf:hidden", SHARE + r"a.pdf"])
def test_unc_outside_the_allowed_share_is_path_outside_root(ref):
    assert df.resolve(ref, [SHARE]) == (None, "PATH_OUTSIDE_ROOT")


def test_dotdot_escapes_root(tmp_path):
    root = _root(tmp_path)
    (tmp_path / "other").mkdir()
    _pdf(tmp_path / "other" / "a.pdf", 1)
    check = _check(tmp_path, str(root) + r"\..\other\a.pdf")
    assert check == df.FileCheck(None, None, None, "PATH_OUTSIDE_ROOT")


def test_forward_slashes_and_case_normalised():
    path, reason = df.resolve("//nscims01.nsc.local/readdocs$/2019/03/Scan 1.PDF", [SHARE])
    assert reason is None and path == r"\\nscims01.nsc.local\readdocs$\2019\03\Scan 1.PDF"


def test_docx_unsupported_format_is_still_copied_to_be_shipped(tmp_path):
    (_root(tmp_path) / "a.docx").write_bytes(b"PK")
    check = _check(tmp_path, str(_root(tmp_path) / "a.docx"))
    assert (check.reason, check.size, check.pages) == ("UNSUPPORTED_FORMAT", 2, None)
    assert check.path is not None and check.path.read_bytes() == b"PK"
    assert df.locate(SHARE + r"\a.rtf", [SHARE]) == (SHARE + r"\a.rtf", None)        # location rules only
    assert df.resolve(SHARE + r"\a.rtf", [SHARE]) == (None, "UNSUPPORTED_FORMAT")
    assert df.resolve(SHARE + r"\noextension", [SHARE]) == (None, "UNSUPPORTED_FORMAT")


# ---------- file rules ----------

def test_missing_file(tmp_path):
    assert _check(tmp_path, str(_root(tmp_path) / "gone.pdf")).reason == "FILE_MISSING"
    (_root(tmp_path) / "folder.pdf").mkdir()
    assert _check(tmp_path, str(_root(tmp_path) / "folder.pdf")).reason == "FILE_MISSING"


def test_empty_file(tmp_path):
    (_root(tmp_path) / "e.pdf").write_bytes(b"")
    assert _check(tmp_path, str(_root(tmp_path) / "e.pdf")).reason == "FILE_EMPTY"


def test_size_over_50mb_is_copied_to_be_shipped_with_its_size_and_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(df, "MAX_BYTES", 100)
    src = _pdf(_root(tmp_path) / "big.pdf", 2)
    check = _check(tmp_path, str(src))
    assert (check.reason, check.size, check.pages) == ("OVER_SIZE_LIMIT", src.stat().st_size, 2) and check.path is not None
    assert df.MAX_BYTES == 100 and df.ATHENA_MAX_BYTES == 50 * 1024 * 1024


def test_size_over_the_ship_limit_is_not_copied(tmp_path, monkeypatch):
    monkeypatch.setattr(df, "MAX_BYTES", 10)
    monkeypatch.setattr(df, "SHIP_MAX_BYTES", 100)
    src = _pdf(_root(tmp_path) / "huge.pdf", 1)
    assert _check(tmp_path, str(src)) == df.FileCheck(None, src.stat().st_size, None, "OVER_SIZE_LIMIT")
    assert list((tmp_path / "copies").iterdir()) == []
    assert df.SHIP_MAX_BYTES == 100 and df.DEFAULT_SHIP_MAX_BYTES == 200 * 1024 * 1024


def test_locked_file_fails(tmp_path, monkeypatch):
    path = _pdf(_root(tmp_path) / "l.pdf", 1)

    def refuse(self, *a, **k):
        raise PermissionError(13, "sharing violation")
    monkeypatch.setattr(Path, "open", refuse)
    assert _check(tmp_path, str(path)).reason == "FILE_LOCKED"


def test_pdf_page_count(tmp_path):
    check = _check(tmp_path, str(_pdf(_root(tmp_path) / "three.pdf", 3)))
    assert check.reason is None and check.pages == 3


def test_pdf_over_175_pages(tmp_path):
    check = _check(tmp_path, str(_pdf(_root(tmp_path) / "many.pdf", 176)))
    assert (check.reason, check.pages) == ("OVER_PAGE_LIMIT", 176) and check.path is not None
    assert _check(tmp_path, str(_pdf(_root(tmp_path) / "max.pdf", 175))).pages == 175


def test_fake_pdf_unreadable(tmp_path):
    (_root(tmp_path) / "fake.pdf").write_bytes(b"hello")
    check = _check(tmp_path, str(_root(tmp_path) / "fake.pdf"))
    assert (check.reason, check.size, check.pages) == ("PAGE_COUNT_UNREADABLE", 5, None) and check.path is not None


def test_encrypted_pdf_unreadable(tmp_path):
    path = _pdf(_root(tmp_path) / "locked.pdf", 2, password="secret")
    assert _check(tmp_path, str(path)).reason == "PAGE_COUNT_UNREADABLE"


def test_multipage_tiff(tmp_path):
    frames = [Image.new("1", (8, 8)) for _ in range(2)]
    path = _root(tmp_path) / "scan.TIF"
    frames[0].save(path, save_all=True, append_images=frames[1:])
    assert _check(tmp_path, str(path)).pages == 2


def test_broken_tiff_unreadable(tmp_path):
    (_root(tmp_path) / "bad.tiff").write_bytes(b"II*\x00garbage")
    assert _check(tmp_path, str(_root(tmp_path) / "bad.tiff")).reason == "PAGE_COUNT_UNREADABLE"


def test_png_one_page(tmp_path):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, "PNG")
    (_root(tmp_path) / "p.png").write_bytes(buf.getvalue())
    assert _check(tmp_path, str(_root(tmp_path) / "p.png")).pages == 1


def test_accepted_returns_local_copy_and_size(tmp_path):
    src = _pdf(_root(tmp_path) / "ok.pdf", 1)
    check = _check(tmp_path, str(src))
    assert check.reason is None and check.size == src.stat().st_size and check.pages == 1
    assert check.path is not None and check.path != src and check.path.read_bytes() == src.read_bytes()


def test_a_file_that_cannot_be_shipped_leaves_no_local_copy(tmp_path):
    for name in ("gone.pdf", "e.pdf"):
        _check(tmp_path, str(_root(tmp_path) / name))
    (_root(tmp_path) / "e.pdf").write_bytes(b"")
    _check(tmp_path, str(_root(tmp_path) / "e.pdf"))
    assert list((tmp_path / "copies").iterdir()) == []


def test_athena_limit_reasons_are_the_shippable_ones():
    assert df.ATHENA_LIMITS == {"UNSUPPORTED_FORMAT", "OVER_SIZE_LIMIT", "OVER_PAGE_LIMIT", "PAGE_COUNT_UNREADABLE"}


# ---------- guarded copy ----------

def test_copy_stops_when_the_file_grows_past_the_limit(tmp_path):
    src, dst = tmp_path / "s.pdf", tmp_path / "d.pdf"
    src.write_bytes(b"x" * 50)
    assert df.copy_guarded(src, dst, max_bytes=10, timeout_s=60, chunk=4) == "OVER_SIZE_LIMIT"
    assert not dst.exists()


def test_copy_stops_after_the_per_file_timeout(tmp_path):
    src, dst = tmp_path / "s.pdf", tmp_path / "d.pdf"
    src.write_bytes(b"x" * 50)
    ticks = iter(range(0, 1000, 30))
    assert df.copy_guarded(src, dst, max_bytes=100, timeout_s=60, chunk=4, clock=lambda: next(ticks)) == "FILE_READ_TIMEOUT"
    assert not dst.exists()


def test_copy_ok(tmp_path):
    src, dst = tmp_path / "s.pdf", tmp_path / "d.pdf"
    src.write_bytes(b"x" * 50)
    assert df.copy_guarded(src, dst, max_bytes=100, timeout_s=60, chunk=4) is None and dst.read_bytes() == b"x" * 50
