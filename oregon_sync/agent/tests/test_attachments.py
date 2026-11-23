"""Unit tests for oregon_sync/agent/sources/attachments.py. Synthetic data only; files live under pytest tmp_path.
   py -m pytest oregon_sync/agent -q"""
from __future__ import annotations

import builtins
import csv
import hashlib
import io
import os
from pathlib import Path

import pytest

from oregon_sync.agent.sources import attachments
from oregon_sync.agent.sources.attachments import COLUMNS, REQUIRED, DocRow, ManifestError, read_manifest, rows_for
from oregon_sync.common import protocol

NAME = "TESTPATIENT"
DOB = "01/15/1970"


def line(**over: str) -> dict[str, str]:
    base = dict.fromkeys(COLUMNS, "")
    base.update(
        PM_PATIENT_ID="P1", PATIENT_LAST_NAME=NAME, PATIENT_FIRST_NAME="TEST", PATIENT_DOB=DOB, DOCUMENT_ID="D1",
        DOCUMENT_TYPE="Lab", DOCUMENT_DATE="02/01/2020", FILE_NAME="a.pdf", FILE_PATH="a.pdf",
    )
    base.update(over)
    return base


def write_csv(path: Path, rows: list[dict[str, str]], columns: tuple[str, ...] = COLUMNS, encoding: str = "utf-8") -> Path:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(rows)
    path.write_bytes(buf.getvalue().encode(encoding))
    return path


@pytest.fixture
def root(tmp_path):
    drop = tmp_path / "drop"
    drop.mkdir()
    return drop


def put(root: Path, rel: str, data: bytes = b"%PDF-1.4 synthetic") -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def run(tmp_path: Path, root: Path, rows: list[dict[str, str]], **kwargs):
    return read_manifest(write_csv(tmp_path / "metadata.csv", rows), root, **kwargs)


def reasons(manifest) -> list[tuple[int, str, str]]:
    return [(r.row, r.document_id, r.reason) for r in manifest.rejects]


def test_columns_and_required():
    assert len(COLUMNS) == 15 and COLUMNS[0] == "PM_PATIENT_ID" and COLUMNS[-1] == "FILE_PATH"
    assert set(REQUIRED) <= set(COLUMNS)


def test_valid_rows_and_digest(tmp_path, root):
    a = put(root, "a.pdf")
    b = put(root, "sub/b.pdf")
    csv_path = write_csv(tmp_path / "metadata.csv", [
        line(), line(DOCUMENT_ID="D2", FILE_NAME="b.pdf", FILE_PATH="sub/b.pdf", PM_PATIENT_ID="P2"),
    ])
    manifest = read_manifest(csv_path, root)
    assert manifest.sha256 == hashlib.sha256(csv_path.read_bytes()).hexdigest()
    assert manifest.rejects == ()
    assert manifest.rows == (DocRow(1, "D1", "P1", a.resolve()), DocRow(2, "D2", "P2", b.resolve()))
    assert all(r.path.is_absolute() for r in manifest.rows)


def test_utf8_bom_and_extra_columns_allowed(tmp_path, root):
    put(root, "a.pdf")
    csv_path = write_csv(tmp_path / "m.csv", [line()], columns=COLUMNS + ("EXTRA",), encoding="utf-8-sig")
    manifest = read_manifest(csv_path, root)
    assert [r.document_id for r in manifest.rows] == ["D1"] and manifest.rejects == ()


def test_header_only_manifest_is_valid(tmp_path, root):
    manifest = run(tmp_path, root, [])
    assert manifest.rows == () and manifest.rejects == ()


def test_not_utf8(tmp_path, root):
    path = tmp_path / "m.csv"
    path.write_bytes(b"PM_PATIENT_ID\n\xff\xfe\x00bad\n")
    with pytest.raises(ManifestError) as err:
        read_manifest(path, root)
    assert err.value.code == "NOT_UTF8" and str(err.value) == "NOT_UTF8"


@pytest.mark.parametrize("drop", ["FILE_PATH", "DOCUMENT_ID"])
def test_missing_columns(tmp_path, root, drop):
    cols = tuple(c for c in COLUMNS if c != drop)
    csv_path = write_csv(tmp_path / "m.csv", [line()], columns=cols)
    with pytest.raises(ManifestError) as err:
        read_manifest(csv_path, root)
    assert err.value.code == "MISSING_COLUMNS" and str(err.value) == "MISSING_COLUMNS"


def test_empty_file_is_missing_columns(tmp_path, root):
    path = tmp_path / "m.csv"
    path.write_bytes(b"")
    with pytest.raises(ManifestError) as err:
        read_manifest(path, root)
    assert err.value.code == "MISSING_COLUMNS"


@pytest.mark.parametrize("column", REQUIRED)
def test_required_blank(tmp_path, root, column):
    put(root, "a.pdf")
    manifest = run(tmp_path, root, [line(**{column: "  "})])
    expected_id = "" if column == "DOCUMENT_ID" else "D1"
    assert reasons(manifest) == [(1, expected_id, "REQUIRED_BLANK")] and manifest.rows == ()


@pytest.mark.parametrize("bad", ["1.23E+12", "4e+5", "123456789012E+3"])
def test_excel_scientific_id_rejected(tmp_path, root, bad):
    put(root, "a.pdf")
    manifest = run(tmp_path, root, [line(DOCUMENT_ID=bad)])
    assert reasons(manifest) == [(1, bad, "ID_SCIENTIFIC_NOTATION")]


def test_duplicate_document_id(tmp_path, root):
    put(root, "a.pdf")
    put(root, "b.pdf")
    manifest = run(tmp_path, root, [line(), line(FILE_NAME="b.pdf", FILE_PATH="b.pdf"), line(DOCUMENT_ID="d1")])
    assert [r.row for r in manifest.rows] == [1, 3]
    assert reasons(manifest) == [(2, "D1", "DUPLICATE_DOCUMENT_ID")]


def test_rejected_row_does_not_reserve_document_id(tmp_path, root):
    put(root, "b.pdf")
    manifest = run(tmp_path, root, [line(), line(FILE_NAME="b.pdf", FILE_PATH="b.pdf")])
    assert reasons(manifest) == [(1, "D1", "FILE_MISSING")]
    assert [r.row for r in manifest.rows] == [2]


@pytest.mark.parametrize("bad", [
    "..\\..\\neveropen.pdf", "C:\\Windows\\neverwin.ini", "\\\\server\\share\\neveropen.pdf", "/etc/neverpasswd",
    "\\neverrooted.pdf", "sub/../../neverup.pdf", "../neverup.pdf", "never.pdf:stream", "C:neverdrive.pdf",
])
def test_path_outside_root_rejected_and_never_opened(tmp_path, root, monkeypatch, bad):
    touched: list[str] = []

    def spy(real):
        def wrapper(*args, **kwargs):
            touched.extend(str(a) for a in args if isinstance(a, (str, bytes, os.PathLike)))
            return real(*args, **kwargs)
        return wrapper

    base = bad.replace("\\", "/").split("/")[-1]
    csv_path = write_csv(tmp_path / "m.csv", [line(FILE_NAME=base, FILE_PATH=bad)])
    for owner, name in [
        (os, "stat"), (os, "lstat"), (os, "scandir"), (os.path, "exists"), (os.path, "realpath"), (builtins, "open"),
        (io, "open"), (Path, "stat"), (Path, "resolve"), (Path, "exists"), (Path, "is_file"), (Path, "open"),
    ]:
        monkeypatch.setattr(owner, name, spy(getattr(owner, name)))
    manifest = read_manifest(csv_path, root)
    assert [r.reason for r in manifest.rejects] == ["PATH_OUTSIDE_ROOT"] and manifest.rows == ()
    assert [t for t in touched if "never" in t.lower()] == []


def test_symlink_escaping_root_rejected(tmp_path, root):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.pdf").write_bytes(b"data")
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this machine")
    manifest = run(tmp_path, root, [line(FILE_NAME="x.pdf", FILE_PATH="link/x.pdf")])
    assert reasons(manifest) == [(1, "D1", "PATH_OUTSIDE_ROOT")]


def test_backslash_relative_path_accepted(tmp_path, root):
    target = put(root, "sub/a.pdf")
    manifest = run(tmp_path, root, [line(FILE_PATH="sub\\a.pdf")])
    assert [r.path for r in manifest.rows] == [target.resolve()]


def test_name_path_mismatch(tmp_path, root):
    put(root, "a.pdf")
    manifest = run(tmp_path, root, [line(FILE_NAME="other.pdf"), line(DOCUMENT_ID="D2", FILE_NAME="A.PDF")])
    assert reasons(manifest) == [(1, "D1", "NAME_PATH_MISMATCH"), (2, "D2", "NAME_PATH_MISMATCH")]


def test_missing_and_empty_file(tmp_path, root):
    put(root, "empty.pdf", b"")
    (root / "folder.pdf").mkdir()
    manifest = run(tmp_path, root, [
        line(FILE_NAME="gone.pdf", FILE_PATH="gone.pdf"),
        line(DOCUMENT_ID="D2", FILE_NAME="empty.pdf", FILE_PATH="empty.pdf"),
        line(DOCUMENT_ID="D3", FILE_NAME="folder.pdf", FILE_PATH="folder.pdf"),
    ])
    assert reasons(manifest) == [(1, "D1", "FILE_MISSING"), (2, "D2", "FILE_EMPTY"), (3, "D3", "FILE_MISSING")]


def test_file_too_large(tmp_path, root):
    put(root, "a.pdf", b"x" * 10)
    put(root, "b.pdf", b"x" * 5)
    manifest = run(tmp_path, root, [line(), line(DOCUMENT_ID="D2", FILE_NAME="b.pdf", FILE_PATH="b.pdf")], max_bytes=5)
    assert reasons(manifest) == [(1, "D1", "FILE_TOO_LARGE")] and [r.document_id for r in manifest.rows] == ["D2"]


def test_default_size_limit_is_five_gb():
    assert attachments.MAX_FILE_BYTES == 5 * 1024**3


def test_rule_order_first_failure_wins(tmp_path, root):
    manifest = run(tmp_path, root, [line(DOCUMENT_ID="1E+5", FILE_PATH="..\\x.pdf", PATIENT_LAST_NAME="")])
    assert reasons(manifest) == [(1, "1E+5", "REQUIRED_BLANK")]


def test_rejects_carry_no_patient_data(tmp_path, root):
    manifest = run(tmp_path, root, [line(FILE_PATH="..\\x.pdf"), line(DOCUMENT_ID="D2", FILE_NAME="z.pdf", FILE_PATH="z.pdf")])
    text = repr(manifest.rejects)
    assert NAME not in text and DOB not in text and "x.pdf" not in text and "z.pdf" not in text
    assert set(vars(manifest.rejects[0])) == {"row", "document_id", "reason"}


def test_every_emitted_reason_is_a_protocol_reason():
    assert set(attachments.EMITTED_REASONS) <= set(protocol.REASONS)


def test_rows_for_filters_by_patient(tmp_path, root):
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        put(root, name)
    manifest = run(tmp_path, root, [
        line(), line(DOCUMENT_ID="D2", PM_PATIENT_ID=" P2 ", FILE_NAME="b.pdf", FILE_PATH="b.pdf"),
        line(DOCUMENT_ID="D3", FILE_NAME="c.pdf", FILE_PATH="c.pdf"),
    ])
    assert [r.document_id for r in rows_for(manifest, {"P1", "P2"})] == ["D1", "D2", "D3"]
    assert [r.document_id for r in rows_for(manifest, {"P2"})] == ["D2"]
    assert rows_for(manifest, set()) == []
